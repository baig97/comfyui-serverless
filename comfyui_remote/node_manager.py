"""ComfyUI-Manager v4 local bridge & automatic missing-node resolver.

Exposes the exact REST + WebSocket contract consumed by `comfyui-frontend-package`'s
native Manager v4 UI and "Install Missing Custom Nodes" dialog, executing the real
install/uninstall/enable/disable/update operations on RunPod Serverless against
`/runpod-volume/runtime/` and syncing refreshed schemas & JS extensions back locally.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

import aiohttp
from aiohttp import web

from comfyui_remote.config import RemoteConfig
from comfyui_remote.metadata_sync import MetadataSyncService
from comfyui_remote.runpod_client import RunPodClient, RunPodError

logger = logging.getLogger(__name__)

VALID_TASK_KINDS = frozenset({"install", "uninstall", "enable", "disable", "update", "update_all"})
TERMINAL_RUNPOD_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED", "TIMED_OUT"})


class ManagerEventSink(Protocol):
    async def send_json(self, event: str, data: Any, sid: str | None = None) -> None: ...


@dataclass
class ManagerTask:
    ui_id: str
    client_id: str
    kind: str
    params: dict[str, Any]
    created_at: str = field(default_factory=lambda: datetime.now(tz=timezone.utc).isoformat())
    done_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    success: bool = False
    result_message: str = ""
    installed_packs: dict[str, Any] = field(default_factory=dict)
    logs: list[str] = field(default_factory=list, repr=False)
    on_job_id: Callable[[str], Any] | None = field(default=None, repr=False)
    on_log: Callable[[str], Any] | None = field(default=None, repr=False)

    def to_queue_dict(self) -> dict[str, Any]:
        return {
            "ui_id": self.ui_id,
            "client_id": self.client_id,
            "kind": self.kind,
            "params": self.params,
            "timestamp": self.created_at,
        }


class LocalNodeManager:
    """Implements ComfyUI-Manager v4 routes backed by RunPod Serverless `manage_nodes` jobs."""

    def __init__(
        self,
        config: RemoteConfig,
        runpod_client: RunPodClient,
        metadata: MetadataSyncService,
        ws_sink: ManagerEventSink,
        on_reboot: Callable[[], Any] | None = None,
        log_subscribers: set[str] | None = None,
    ) -> None:
        self.config = config
        self.runpod = runpod_client
        self.metadata = metadata
        self.ws = ws_sink
        self._on_reboot = on_reboot
        self.log_subscribers: set[str] = log_subscribers if log_subscribers is not None else set()

        self._lock = asyncio.Lock()
        self._pending: list[ManagerTask] = []
        self._running: list[ManagerTask] = []
        self._history: dict[str, dict[str, Any]] = {}
        self._worker_task: asyncio.Task[None] | None = None
        self._registry_cache: dict[str, dict[str, Any] | None] = {}

    async def stop(self) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            self._worker_task = None

    def get_installed_packs(self) -> dict[str, dict[str, Any]]:
        return self.metadata.get_installed_nodes()

    def get_import_fail_info(self) -> dict[str, dict[str, Any]]:
        return self.metadata.get_import_fail_info()

    def get_task_state(self) -> dict[str, Any]:
        return {
            "history": dict(self._history),
            "running_queue": [t.to_queue_dict() for t in self._running],
            "pending_queue": [t.to_queue_dict() for t in self._pending],
            "installed_packs": self.get_installed_packs(),
        }

    def get_queue_status(self, client_id: str | None = None) -> dict[str, Any]:
        running = [
            t.to_queue_dict()
            for t in self._running
            if not client_id or t.client_id == client_id
        ]
        pending = [
            t.to_queue_dict()
            for t in self._pending
            if not client_id or t.client_id == client_id
        ]
        done = [
            h
            for h in self._history.values()
            if not client_id or h.get("client_id") == client_id
        ]
        in_progress = len(running)
        total = len(done) + in_progress + len(pending)
        return {
            "total_count": total,
            "done_count": len(done),
            "in_progress_count": in_progress,
            "is_processing": (in_progress + len(pending)) > 0,
            "running_queue": running,
            "pending_queue": pending,
        }

    def get_history(
        self,
        ui_id: str | None = None,
        max_items: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        if ui_id:
            item = self._history.get(ui_id)
            return {"history": {ui_id: item} if item is not None else {}}
        items = list(self._history.items())
        sliced = items[max(0, offset) :]
        if max_items is not None and max_items > 0:
            sliced = sliced[:max_items]
        return {"history": dict(sliced)}

    async def enqueue_task(
        self,
        kind: str,
        params: dict[str, Any],
        ui_id: str | None = None,
        client_id: str = "unknown",
        auto_start: bool = True,
        on_job_id: Callable[[str], Any] | None = None,
        on_log: Callable[[str], Any] | None = None,
    ) -> ManagerTask:
        norm_kind = kind.strip().lower()
        if norm_kind not in VALID_TASK_KINDS:
            raise ValueError(f"Unsupported manager task kind: {kind!r}")

        if norm_kind == "install":
            repo_url = str(params.get("repository") or params.get("url") or "").strip()
            pack_id = str(params.get("id") or params.get("cnr_id") or params.get("node_name") or "").strip()
            if repo_url and not pack_id and not self.config.server.allow_git_url_installs:
                raise PermissionError("Installing custom nodes from raw git URLs is disabled by configuration.")

        task = ManagerTask(
            ui_id=ui_id or uuid.uuid4().hex,
            client_id=client_id or "unknown",
            kind=norm_kind,
            params=dict(params or {}),
            on_job_id=on_job_id,
            on_log=on_log,
        )
        async with self._lock:
            self._pending.append(task)

        if auto_start:
            await self.start_queue()
        return task

    async def start_queue(self) -> bool:
        async with self._lock:
            if self._worker_task is None or self._worker_task.done():
                if not self._pending:
                    return False
                self._worker_task = asyncio.create_task(
                    self._process_queue(), name="comfyui-remote-node-manager"
                )
                return True
            return True

    async def _emit_log(self, line: str, client_id: str | None = None) -> None:
        ts = datetime.now(tz=timezone.utc).isoformat()
        payload = {"entries": [{"t": ts, "m": line if line.endswith("\n") else f"{line}\n"}]}
        targets = set(self.log_subscribers)
        if client_id and client_id != "unknown":
            targets.add(client_id)
        if not targets:
            await self.ws.send_json("logs", payload, None)
        else:
            for sid in targets:
                await self.ws.send_json("logs", payload, sid)

    async def _process_queue(self) -> None:
        while True:
            async with self._lock:
                if not self._pending:
                    break
                task = self._pending.pop(0)
                self._running.append(task)

            await self.ws.send_json(
                "cm-task-started",
                {"ui_id": task.ui_id, "state": self.get_task_state()},
                None,
            )
            await self.ws.send_json("cm-queue-status", self.get_queue_status(), None)

            success = False
            result_msg = ""
            try:
                success, result_msg = await self._execute_remote_manage_task(task)
            except Exception as exc:
                logger.exception("Manager task %s (%s) failed", task.ui_id, task.kind)
                success = False
                result_msg = str(exc)
                await self._emit_log(f"[ERROR] {result_msg}", task.client_id)

            status_obj = {
                "status_str": "success" if success else "error",
                "completed": True,
                "messages": [] if success else [result_msg],
            }
            history_record = {
                "ui_id": task.ui_id,
                "client_id": task.client_id,
                "kind": task.kind,
                "params": task.params,
                "status": status_obj,
                "result": result_msg or ("ok" if success else "error"),
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            }

            async with self._lock:
                if task in self._running:
                    self._running.remove(task)
                self._history[task.ui_id] = history_record
                task.success = success
                task.result_message = result_msg
                task.installed_packs = self.get_installed_packs()
                task.done_event.set()

            await self.ws.send_json(
                "cm-task-completed",
                {
                    "ui_id": task.ui_id,
                    "state": self.get_task_state(),
                    "status": status_obj,
                    "result": history_record["result"],
                },
                None,
            )
            await self.ws.send_json("cm-queue-status", self.get_queue_status(), None)

    async def _poll_manage_job(
        self,
        rp_job_id: str,
        *,
        client_id: str,
        on_log: Callable[[str], Any] | None = None,
        task: ManagerTask | None = None,
    ) -> tuple[bool, str]:
        deadline = time.monotonic() + self.config.server.node_install_timeout_seconds
        poll_interval = self.config.runpod.stream_poll_interval
        complete_chunk: dict[str, Any] | None = None

        async def _record_log(line: str) -> None:
            if task is not None:
                task.logs.append(line)
                if len(task.logs) > 60:
                    del task.logs[:-60]
            if on_log is not None:
                try:
                    on_log(line)
                except Exception as exc:
                    logger.debug("Scoped log callback error: %s", exc)
            await self._emit_log(line, client_id)

        async def _consume(chunk: dict[str, Any]) -> None:
            nonlocal complete_chunk
            kind = chunk.get("kind")
            if kind == "log":
                line = str(chunk.get("line", ""))
                if line:
                    await _record_log(line)
            elif kind == "manage_complete":
                complete_chunk = chunk

        while True:
            if time.monotonic() >= deadline:
                try:
                    await self.runpod.cancel(rp_job_id)
                except Exception:
                    pass
                return False, f"Node management job {rp_job_id} timed out."

            stream_resp = await self.runpod.stream(rp_job_id)
            status = str(stream_resp.get("status", "IN_PROGRESS"))
            for item in stream_resp.get("stream") or []:
                payload = item.get("output") if isinstance(item, dict) and "output" in item else item
                if isinstance(payload, dict):
                    await _consume(payload)

            if status in TERMINAL_RUNPOD_STATUSES:
                if complete_chunk is None:
                    try:
                        st = await self.runpod.status(rp_job_id)
                        out = st.get("output")
                        if isinstance(out, list):
                            for entry in out:
                                if isinstance(entry, dict):
                                    await _consume(entry)
                        elif isinstance(out, dict):
                            await _consume(out)
                        if complete_chunk is None and st.get("error"):
                            return False, str(st["error"])
                    except Exception as exc:
                        logger.warning("Failed fetching final status for manage job %s: %s", rp_job_id, exc)
                break

            await asyncio.sleep(poll_interval)

        if complete_chunk is None:
            return False, f"RunPod manage_nodes job {rp_job_id} ended without a completion payload."

        if isinstance(complete_chunk.get("installed_packs"), dict):
            self.metadata.set_installed_nodes_cache(complete_chunk["installed_packs"])
        if isinstance(complete_chunk.get("import_fail_info"), dict):
            self.metadata.set_import_fail_info_cache(complete_chunk["import_fail_info"])

        # Pull refreshed _meta/* (object_info + extensions.tar.gz + installed_nodes) via S3
        try:
            await self.metadata.sync_from_volume(force=True)
        except Exception as exc:
            logger.warning("Post-manage volume sync failed: %s", exc)

        ok = bool(complete_chunk.get("success", False))
        err = complete_chunk.get("error")
        return ok, (str(err) if err else "ok")

    async def _execute_remote_manage_task(self, task: ManagerTask) -> tuple[bool, str]:
        if not self.runpod.configured:
            raise RunPodError("RunPod Serverless endpoint is not configured.")

        job_input = {
            "mode": "manage_nodes",
            "action": task.kind,
            "params": task.params,
        }
        run_resp = await self.runpod.run(job_input)
        rp_job_id = str(run_resp.get("id", ""))
        if not rp_job_id:
            raise RunPodError(f"RunPod /run did not return a job id: {run_resp}")

        if task.on_job_id is not None:
            try:
                task.on_job_id(rp_job_id)
            except Exception as exc:
                logger.debug("on_job_id callback error: %s", exc)

        dispatch_line = f"[comfyui-remote] Dispatched '{task.kind}' job {rp_job_id} to RunPod Serverless..."
        task.logs.append(dispatch_line)
        if task.on_log is not None:
            try:
                task.on_log(dispatch_line)
            except Exception:
                pass
        await self._emit_log(dispatch_line, task.client_id)

        return await self._poll_manage_job(
            rp_job_id,
            client_id=task.client_id,
            on_log=task.on_log,
            task=task,
        )

    async def resume_remote_manage_job(
        self,
        rp_job_id: str,
        *,
        client_id: str = "resume",
        on_log: Callable[[str], Any] | None = None,
    ) -> tuple[bool, str]:
        """Re-attach to an in-flight RunPod `manage_nodes` job after a local server restart."""
        if not self.runpod.configured:
            return False, "RunPod Serverless endpoint is not configured."
        resume_line = f"[comfyui-remote] Re-attaching to in-flight RunPod job {rp_job_id}..."
        if on_log is not None:
            try:
                on_log(resume_line)
            except Exception:
                pass
        return await self._poll_manage_job(
            rp_job_id,
            client_id=client_id,
            on_log=on_log,
            task=None,
        )

    async def run_task_and_wait(
        self,
        kind: str,
        params: dict[str, Any],
        client_id: str = "cli",
        on_job_id: Callable[[str], Any] | None = None,
        on_log: Callable[[str], Any] | None = None,
    ) -> ManagerTask:
        task = await self.enqueue_task(
            kind=kind,
            params=params,
            client_id=client_id,
            auto_start=True,
            on_job_id=on_job_id,
            on_log=on_log,
        )
        await task.done_event.wait()
        return task

    # --- Automatic Missing-Node Detection & Registry Resolution ---

    async def find_missing_node_types(self, prompt: dict[str, Any]) -> list[str]:
        """Return sorted list of node `class_type`s in `prompt` missing from known `/object_info`."""
        obj_info = await self.metadata.get_object_info()
        missing: set[str] = set()
        for node in prompt.values():
            if not isinstance(node, dict):
                continue
            cls_type = node.get("class_type")
            if isinstance(cls_type, str) and cls_type and cls_type not in obj_info:
                missing.add(cls_type)
        return sorted(missing)

    async def resolve_node_type_to_pack(self, class_type: str) -> dict[str, Any] | None:
        """Resolve a missing ComfyUI node `class_type` to a Registry pack ID or git URL."""
        override = self.config.server.node_class_overrides.get(class_type)
        if override:
            if override.startswith(("http://", "https://", "git@")):
                return {"repository": override}
            return {"id": override, "selected_version": "latest"}

        if class_type in self._registry_cache:
            return self._registry_cache[class_type]

        base = self.config.server.comfy_registry_url.rstrip("/")
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15.0)) as session:
                # Comfy Registry comfy-nodes search endpoint
                q = urllib.parse.urlencode({"comfy_node_name": class_type, "limit": 5})
                for endpoint in (f"{base}/nodes/search?{q}", f"{base}/comfy-nodes?{q}"):
                    async with session.get(endpoint) as resp:
                        if resp.status != 200:
                            continue
                        data = await resp.json()
                        nodes_list = (
                            data.get("nodes")
                            or data.get("comfy_nodes")
                            or (data if isinstance(data, list) else [])
                        )
                        for entry in nodes_list:
                            if not isinstance(entry, dict):
                                continue
                            pack_id = entry.get("id") or entry.get("node_id") or entry.get("pack_id")
                            if pack_id:
                                resolved = {"id": str(pack_id), "selected_version": "latest"}
                                if entry.get("repository"):
                                    resolved["repository"] = str(entry["repository"])
                                self._registry_cache[class_type] = resolved
                                return resolved
        except Exception as exc:
            logger.warning("Registry lookup failed for node '%s': %s", class_type, exc)

        self._registry_cache[class_type] = None
        return None

    async def auto_install_missing_for_prompt(
        self, prompt: dict[str, Any], client_id: str | None = None
    ) -> dict[str, Any]:
        """Resolve and install any missing custom nodes required by `prompt` on RunPod."""
        missing = await self.find_missing_node_types(prompt)
        if not missing:
            return {"missing": [], "installed": [], "unresolved": [], "failed": []}

        packs_to_install: dict[str, dict[str, Any]] = {}
        unresolved: list[str] = []

        for cls_type in missing:
            resolved = await self.resolve_node_type_to_pack(cls_type)
            if resolved is None:
                unresolved.append(cls_type)
                continue
            dedup_key = str(resolved.get("id") or resolved.get("repository"))
            packs_to_install[dedup_key] = resolved

        installed: list[str] = []
        failed: list[dict[str, str]] = []
        for key, params in packs_to_install.items():
            await self._emit_log(
                f"[comfyui-remote] Auto-installing missing custom node pack '{key}'...",
                client_id,
            )
            task = await self.run_task_and_wait(
                kind="install",
                params=params,
                client_id=client_id or "auto-install",
            )
            if task.success:
                installed.append(key)
            else:
                failed.append({"pack": key, "error": task.result_message})

        if installed and self._on_reboot is not None:
            res = self._on_reboot()
            if asyncio.iscoroutine(res):
                await res

        return {
            "missing": missing,
            "installed": installed,
            "unresolved": unresolved,
            "failed": failed,
        }

    # --- Export helper for baking into worker/custom_nodes.txt ---

    def export_custom_nodes_txt(self) -> str:
        lines = [
            "# Auto-exported by comfyui-remote from RunPod Network Volume installed nodes",
        ]
        for pack_id, info in sorted(self.get_installed_packs().items()):
            if not info.get("enabled", True):
                continue
            repo = info.get("repository")
            if repo:
                lines.append(str(repo))
            else:
                lines.append(f"# {pack_id} (ver={info.get('ver', 'unknown')}, registry pack without git URL)")
        return "\n".join(lines) + "\n"

    # --- Route registration (ComfyUI-Manager v4 contract) ---

    def add_routes(self, routes: web.RouteTableDef) -> None:
        @routes.get("/customnode/installed")
        async def get_installed(request: web.Request) -> web.Response:
            return web.json_response(self.get_installed_packs())

        @routes.get("/customnode/import_fail_info")
        async def get_import_fail_info(request: web.Request) -> web.Response:
            return web.json_response(self.get_import_fail_info())

        @routes.post("/customnode/import_fail_info_bulk")
        async def post_import_fail_info_bulk(request: web.Request) -> web.Response:
            try:
                body = await request.json()
            except json.JSONDecodeError:
                body = {}
            all_fails = self.get_import_fail_info()
            result: dict[str, Any] = {}
            for cnr_id in body.get("cnr_ids") or []:
                if cnr_id in all_fails:
                    result[cnr_id] = all_fails[cnr_id]
            for url in body.get("urls") or []:
                if url in all_fails:
                    result[url] = all_fails[url]
            return web.json_response(result)

        @routes.get("/manager/is_legacy_manager_ui")
        async def is_legacy_ui(request: web.Request) -> web.Response:
            return web.json_response({"is_legacy_manager_ui": False})

        @routes.get("/manager/queue/status")
        async def queue_status(request: web.Request) -> web.Response:
            client_id = request.rel_url.query.get("client_id")
            return web.json_response(self.get_queue_status(client_id=client_id))

        @routes.get("/manager/queue/history")
        async def queue_history(request: web.Request) -> web.Response:
            q = request.rel_url.query
            ui_id = q.get("ui_id")
            max_items = int(q["max_items"]) if q.get("max_items", "").isdigit() else None
            offset = int(q["offset"]) if q.get("offset", "").isdigit() else 0
            return web.json_response(self.get_history(ui_id=ui_id, max_items=max_items, offset=offset))

        @routes.post("/manager/queue/task")
        async def post_queue_task(request: web.Request) -> web.Response:
            try:
                body = await request.json()
            except json.JSONDecodeError:
                return web.json_response({"message": "Request body must be valid JSON"}, status=400)
            if not isinstance(body, dict):
                return web.json_response({"message": "Request body must be a JSON object"}, status=400)

            kind = str(body.get("kind") or "")
            params = body.get("params") or {}
            ui_id = body.get("ui_id")
            client_id = str(body.get("client_id") or "unknown")
            try:
                task = await self.enqueue_task(
                    kind=kind,
                    params=params,
                    ui_id=ui_id,
                    client_id=client_id,
                    auto_start=True,
                )
            except PermissionError as exc:
                return web.json_response({"message": str(exc)}, status=403)
            except ValueError as exc:
                return web.json_response({"message": str(exc)}, status=400)

            return web.json_response(
                {
                    "ui_id": task.ui_id,
                    "status": "queued",
                    "state": self.get_task_state(),
                }
            )

        @routes.post("/manager/queue/start")
        async def post_queue_start(request: web.Request) -> web.Response:
            started = await self.start_queue()
            return web.json_response({"started": started, **self.get_queue_status()})

        @routes.post("/manager/queue/update_all")
        async def post_update_all(request: web.Request) -> web.Response:
            try:
                body = await request.json()
            except Exception:
                body = {}
            ui_id = body.get("ui_id") if isinstance(body, dict) else None
            client_id = str(body.get("client_id") or "unknown") if isinstance(body, dict) else "unknown"
            task = await self.enqueue_task(
                kind="update_all",
                params=body if isinstance(body, dict) else {},
                ui_id=ui_id,
                client_id=client_id,
                auto_start=True,
            )
            return web.json_response({"ui_id": task.ui_id, "status": "queued"})

        @routes.post("/manager/queue/update_comfyui")
        async def post_update_comfyui(request: web.Request) -> web.Response:
            return web.json_response(
                {
                    "message": (
                        "ComfyUI core is baked into the RunPod worker Docker image. "
                        "Rebuild worker/Dockerfile to upgrade ComfyUI core."
                    )
                },
                status=400,
            )

        @routes.post("/manager/reboot")
        async def post_reboot(request: web.Request) -> web.Response:
            try:
                await self.metadata.sync_from_volume(force=True)
            except Exception as exc:
                logger.warning("Volume sync during manager reboot failed: %s", exc)
            if self._on_reboot is not None:
                res = self._on_reboot()
                if asyncio.iscoroutine(res):
                    await res
            return web.json_response({"rebooted": True})
