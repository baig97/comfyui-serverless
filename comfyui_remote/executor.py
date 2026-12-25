"""Remote execution orchestrator bridging ComfyUI's prompt queue to RunPod Serverless."""

from __future__ import annotations

import asyncio
import base64
import heapq
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

from comfyui_remote.config import RemoteConfig
from comfyui_remote.jobs import JobStatus, validate_job_id
from comfyui_remote.media import MediaManager
from comfyui_remote.runpod_client import RunPodClient, RunPodError
from comfyui_remote.state_store import HistoryStore

logger = logging.getLogger(__name__)

SENSITIVE_EXTRA_DATA_KEYS = ("auth_token_comfy_org", "api_key_comfy_org")
TERMINAL_RUNPOD_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED", "TIMED_OUT"})


class WSBroadcaster(Protocol):
    async def send_json(self, event: str, data: Any, sid: str | None = None) -> None: ...

    async def send_preview(
        self,
        image_bytes: bytes,
        image_type: str,
        metadata: dict[str, Any] | None,
        sid: str | None = None,
    ) -> None: ...


@dataclass(order=True)
class QueuedPrompt:
    priority: float
    seq: int
    prompt_id: str = field(compare=False)
    prompt: dict[str, Any] = field(compare=False)
    extra_data: dict[str, Any] = field(compare=False)
    outputs_to_execute: list[str] = field(compare=False)
    partial_execution_targets: list[str] | None = field(default=None, compare=False)
    sensitive: dict[str, Any] = field(default_factory=dict, compare=False)

    def as_queue_tuple(self) -> tuple[Any, ...]:
        return (
            self.priority,
            self.prompt_id,
            self.prompt,
            self.extra_data,
            self.outputs_to_execute,
        )


@dataclass
class RunningPrompt:
    queued: QueuedPrompt
    runpod_job_id: str | None = None
    task: asyncio.Task[None] | None = None
    cancel_requested: bool = False
    cancel_sent: bool = False
    last_node_id: str | None = None
    outputs: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    status_messages: list[list[Any]] = field(default_factory=list)


class RemoteExecutor:
    """Manages local prompt queue and dispatches executions to RunPod Serverless."""

    def __init__(
        self,
        config: RemoteConfig,
        runpod_client: RunPodClient,
        media_manager: MediaManager,
        history_store: HistoryStore,
        ws_broadcaster: WSBroadcaster,
        node_manager: Any = None,
    ) -> None:
        self.config = config
        self.runpod = runpod_client
        self.media = media_manager
        self.history = history_store
        self.ws = ws_broadcaster
        self.node_manager = node_manager

        self._lock = asyncio.Lock()
        self._pending: list[QueuedPrompt] = []
        self._running: dict[str, RunningPrompt] = {}
        self._seq_counter = 0
        self._number_counter = 0
        self._wakeup = asyncio.Event()
        self._dispatcher_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._semaphore = asyncio.Semaphore(config.server.max_concurrent_jobs)

    async def start(self) -> None:
        if self._dispatcher_task is None or self._dispatcher_task.done():
            self._stopping = False
            self._dispatcher_task = asyncio.create_task(
                self._dispatch_loop(), name="comfyui-remote-dispatcher"
            )

    async def stop(self) -> None:
        self._stopping = True
        self._wakeup.set()
        if self._dispatcher_task is not None:
            self._dispatcher_task.cancel()
            try:
                await self._dispatcher_task
            except asyncio.CancelledError:
                pass
            self._dispatcher_task = None

        # Cancel any in-flight tasks gracefully
        tasks = [r.task for r in self._running.values() if r.task is not None and not r.task.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def get_tasks_remaining(self) -> int:
        return len(self._pending) + len(self._running)

    def get_queue_info(self) -> dict[str, Any]:
        return {"exec_info": {"queue_remaining": self.get_tasks_remaining()}}

    def get_current_queue(self) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
        running = [r.queued.as_queue_tuple() for r in self._running.values()]
        queued = [q.as_queue_tuple() for q in sorted(self._pending)]
        return running, queued

    def get_active_node_for_client(self, client_id: str) -> str | None:
        for r in self._running.values():
            if r.queued.extra_data.get("client_id") == client_id and r.last_node_id is not None:
                return r.last_node_id
        return None

    async def _emit_queue_status(self) -> None:
        await self.ws.send_json("status", {"status": self.get_queue_info()})

    def validate_basic_prompt(
        self, prompt: Any
    ) -> tuple[bool, dict[str, Any] | None, list[str]]:
        """Lightweight local structural check before queueing."""
        if not isinstance(prompt, dict) or not prompt:
            return (
                False,
                {
                    "type": "no_prompt",
                    "message": "No prompt provided",
                    "details": "Prompt must be a non-empty JSON object of nodes",
                    "extra_info": {},
                },
                [],
            )

        for node_id, node_data in prompt.items():
            if not isinstance(node_data, dict) or "class_type" not in node_data:
                return (
                    False,
                    {
                        "type": "missing_node_type",
                        "message": f"Node '#{node_id}' is missing class_type.",
                        "details": f"Node ID '#{node_id}'",
                        "extra_info": {"node_id": node_id},
                    },
                    [],
                )

        return True, None, list(prompt.keys())

    async def enqueue_prompt(
        self, json_data: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        """Validate basic structure and enqueue a ComfyUI prompt for RunPod execution."""
        if not self.runpod.configured:
            return (
                503,
                {
                    "error": {
                        "type": "runpod_not_configured",
                        "message": "RunPod Serverless endpoint is not configured",
                        "details": "Set RUNPOD_API_KEY and RUNPOD_ENDPOINT_ID before running workflows.",
                        "extra_info": {},
                    },
                    "node_errors": {},
                },
            )

        if "prompt" not in json_data:
            return (
                400,
                {
                    "error": {
                        "type": "no_prompt",
                        "message": "No prompt provided",
                        "details": "No prompt provided",
                        "extra_info": {},
                    },
                    "node_errors": {},
                },
            )

        prompt = json_data["prompt"]
        client_prompt_id = json_data.get("prompt_id")
        if client_prompt_id is None:
            prompt_id = str(uuid.uuid4())
        else:
            try:
                prompt_id = validate_job_id(client_prompt_id)
            except ValueError:
                return (
                    400,
                    {
                        "error": {
                            "type": "invalid_prompt_id",
                            "message": "prompt_id must be a valid UUID",
                            "details": "prompt_id must be a canonical lowercase hyphenated UUID",
                            "extra_info": {},
                        },
                        "node_errors": {},
                    },
                )

        ok, err, outputs_to_execute = self.validate_basic_prompt(prompt)
        if not ok:
            return 400, {"error": err, "node_errors": {}}

        async with self._lock:
            if "number" in json_data:
                number = float(json_data["number"])
            else:
                number = float(self._number_counter)
                if json_data.get("front"):
                    number = -number
                self._number_counter += 1

            extra_data = dict(json_data.get("extra_data") or {})
            if "client_id" in json_data:
                extra_data["client_id"] = json_data["client_id"]

            sensitive: dict[str, Any] = {}
            for key in SENSITIVE_EXTRA_DATA_KEYS:
                if key in extra_data:
                    sensitive[key] = extra_data.pop(key)

            extra_data["create_time"] = int(time.time() * 1000)
            partial_targets = json_data.get("partial_execution_targets")

            item = QueuedPrompt(
                priority=number,
                seq=self._seq_counter,
                prompt_id=prompt_id,
                prompt=prompt,
                extra_data=extra_data,
                outputs_to_execute=outputs_to_execute,
                partial_execution_targets=partial_targets,
                sensitive=sensitive,
            )
            self._seq_counter += 1
            heapq.heappush(self._pending, item)

        self._wakeup.set()
        await self._emit_queue_status()
        return 200, {"prompt_id": prompt_id, "number": number, "node_errors": {}}

    async def clear_queue(self) -> None:
        async with self._lock:
            self._pending.clear()
        await self._emit_queue_status()

    async def delete_pending(self, prompt_id: str) -> bool:
        removed = False
        async with self._lock:
            for idx, item in enumerate(self._pending):
                if item.prompt_id == prompt_id:
                    self._pending.pop(idx)
                    heapq.heapify(self._pending)
                    removed = True
                    break
        if removed:
            await self._emit_queue_status()
        return removed

    async def interrupt(self, prompt_id: str | None = None) -> bool:
        """Interrupt a specific running prompt or all running prompts."""
        targets: list[RunningPrompt] = []
        async with self._lock:
            if prompt_id is not None:
                rp = self._running.get(prompt_id)
                if rp is not None:
                    rp.cancel_requested = True
                    targets.append(rp)
            else:
                for rp in self._running.values():
                    rp.cancel_requested = True
                    targets.append(rp)

        for rp in targets:
            if rp.runpod_job_id and not rp.cancel_sent:
                rp.cancel_sent = True
                try:
                    await self.runpod.cancel(rp.runpod_job_id)
                except Exception as exc:
                    logger.warning(
                        "RunPod cancel failed for job %s (prompt %s): %s",
                        rp.runpod_job_id,
                        rp.queued.prompt_id,
                        exc,
                    )
        return len(targets) > 0

    async def cancel_job(self, job_id: str) -> bool:
        """Cancel a job regardless of whether it is pending or running (idempotent)."""
        if await self.delete_pending(job_id):
            return True
        return await self.interrupt(job_id)

    async def _dispatch_loop(self) -> None:
        while not self._stopping:
            item: QueuedPrompt | None = None
            async with self._lock:
                if self._pending:
                    item = heapq.heappop(self._pending)
            if item is None:
                self._wakeup.clear()
                await self._wakeup.wait()
                continue

            await self._semaphore.acquire()
            if self._stopping:
                self._semaphore.release()
                break

            running = RunningPrompt(queued=item)
            async with self._lock:
                self._running[item.prompt_id] = running
            await self._emit_queue_status()

            task = asyncio.create_task(
                self._run_prompt_wrapper(running),
                name=f"runpod-job-{item.prompt_id[:8]}",
            )
            running.task = task

    async def _run_prompt_wrapper(self, running: RunningPrompt) -> None:
        try:
            await self._execute_on_runpod(running)
        finally:
            async with self._lock:
                self._running.pop(running.queued.prompt_id, None)
            self._semaphore.release()
            await self._emit_queue_status()
            self._wakeup.set()

    async def _execute_on_runpod(self, running: RunningPrompt) -> None:
        queued = running.queued
        prompt_id = queued.prompt_id
        client_id = queued.extra_data.get("client_id")
        start_ts = int(time.time() * 1000)

        # Merge sensitive keys back for remote execution only (never stored in history)
        worker_extra = dict(queued.extra_data)
        worker_extra.update(queued.sensitive)

        job_input: dict[str, Any] = {
            "mode": "execute",
            "prompt": queued.prompt,
            "prompt_id": prompt_id,
            "extra_data": worker_extra,
            "timeout": self.config.runpod.job_timeout_seconds,
        }
        if queued.partial_execution_targets is not None:
            job_input["partial_execution_targets"] = queued.partial_execution_targets

        success = False
        interrupted = False
        saw_start_event = False
        saw_terminal_chunk = False
        error_payload: dict[str, Any] | None = None

        async def _record_and_emit(ev: str, data: dict[str, Any], broadcast: bool = False) -> None:
            payload = dict(data)
            payload.setdefault("prompt_id", prompt_id)
            payload.setdefault("timestamp", int(time.time() * 1000))
            if ev in (
                "execution_start",
                "execution_cached",
                "execution_success",
                "execution_error",
                "execution_interrupted",
            ):
                running.status_messages.append([ev, payload])
            target_sid = None if broadcast else client_id
            await self.ws.send_json(ev, payload, target_sid)

        async def _handle_chunk(chunk: dict[str, Any]) -> None:
            nonlocal success, interrupted, saw_start_event, saw_terminal_chunk, error_payload
            if not isinstance(chunk, dict):
                return
            kind = chunk.get("kind")

            if kind == "ws_event":
                ev = str(chunk.get("event", ""))
                data = chunk.get("data")
                if not isinstance(data, dict):
                    data = {}
                if ev == "execution_start":
                    saw_start_event = True
                elif ev == "executing":
                    running.last_node_id = data.get("node")
                elif ev == "executed":
                    node_id = data.get("node")
                    node_out = data.get("output")
                    if node_id is not None and isinstance(node_out, dict):
                        running.outputs[str(node_id)] = node_out
                        # Pre-sync files from S3 before emitting `executed` so /view hits local disk
                        await self.media.sync_outputs_from_volume({str(node_id): node_out})
                elif ev == "execution_success":
                    success = True
                elif ev == "execution_error":
                    error_payload = data
                elif ev == "execution_interrupted":
                    interrupted = True
                await _record_and_emit(ev, data, broadcast=(ev == "execution_interrupted"))

            elif kind == "preview":
                b64 = chunk.get("image_b64")
                if b64:
                    try:
                        img_bytes = base64.b64decode(b64)
                        await self.ws.send_preview(
                            img_bytes,
                            str(chunk.get("image_type", "JPEG")),
                            chunk.get("metadata"),
                            sid=client_id,
                        )
                    except Exception as exc:
                        logger.debug("Skipping malformed preview chunk: %s", exc)

            elif kind == "validation_error":
                saw_terminal_chunk = True
                err_info = chunk.get("error") or {}
                node_errors = chunk.get("node_errors") or {}
                err_msg = err_info.get("message", "Prompt validation failed on remote worker")
                details = err_info.get("details", "")
                error_payload = {
                    "prompt_id": prompt_id,
                    "node_id": next(iter(node_errors.keys()), None),
                    "node_type": (
                        node_errors[next(iter(node_errors.keys()))].get("class_type")
                        if node_errors
                        else None
                    ),
                    "exception_type": err_info.get("type", "ValidationError"),
                    "exception_message": f"{err_msg}: {details}" if details else err_msg,
                    "node_errors": node_errors,
                    "traceback": [],
                }
                await _record_and_emit("execution_error", error_payload)

            elif kind == "complete":
                saw_terminal_chunk = True
                if isinstance(chunk.get("outputs"), dict):
                    running.outputs.update(chunk["outputs"])
                if isinstance(chunk.get("meta"), dict):
                    running.meta.update(chunk["meta"])
                success = bool(chunk.get("success", success))
                interrupted = bool(chunk.get("interrupted", interrupted))
                if chunk.get("error") and error_payload is None:
                    error_payload = chunk["error"]
                if running.outputs:
                    await self.media.sync_outputs_from_volume(running.outputs)

        try:
            # Opt-in pre-flight auto-installation of missing custom nodes
            if self.config.server.auto_install_missing_nodes and self.node_manager is not None:
                auto_res = await self.node_manager.auto_install_missing_for_prompt(
                    queued.prompt, client_id=client_id
                )
                if auto_res.get("failed"):
                    failed_desc = ", ".join(
                        f"{f['pack']}: {f['error']}" for f in auto_res["failed"]
                    )
                    error_payload = {
                        "prompt_id": prompt_id,
                        "exception_type": "CustomNodeAutoInstallError",
                        "exception_message": f"Failed to auto-install required custom nodes: {failed_desc}",
                        "traceback": [],
                    }
                    await _record_and_emit("execution_error", error_payload)
                    return

            run_resp = await self.runpod.run(job_input)
            runpod_job_id = str(run_resp.get("id", ""))
            if not runpod_job_id:
                raise RunPodError(f"RunPod /run did not return a job id: {run_resp}")
            running.runpod_job_id = runpod_job_id
            logger.info("Submitted prompt %s -> RunPod job %s", prompt_id, runpod_job_id)

            submitted_at = time.monotonic()
            in_progress_started_at: float | None = None
            poll_interval = self.config.runpod.stream_poll_interval
            last_rp_status = str(run_resp.get("status", "IN_QUEUE")).upper()
            if last_rp_status == "IN_PROGRESS":
                in_progress_started_at = submitted_at

            while True:
                if running.cancel_requested:
                    interrupted = True
                    if not running.cancel_sent:
                        running.cancel_sent = True
                        try:
                            await self.runpod.cancel(runpod_job_id)
                        except Exception:
                            pass
                    await _record_and_emit(
                        "execution_interrupted",
                        {"prompt_id": prompt_id, "node_id": running.last_node_id, "executed": []},
                        broadcast=True,
                    )
                    break

                now = time.monotonic()
                if in_progress_started_at is None:
                    queue_limit = self.config.runpod.queue_timeout_seconds
                    if now - submitted_at >= queue_limit:
                        if not running.cancel_sent:
                            running.cancel_sent = True
                            try:
                                await self.runpod.cancel(runpod_job_id)
                            except Exception:
                                pass
                        error_payload = {
                            "prompt_id": prompt_id,
                            "exception_type": "TimeoutError",
                            "exception_message": (
                                f"RunPod job {runpod_job_id} waited in queue for {queue_limit:.0f}s "
                                "without starting on a worker"
                            ),
                            "traceback": [],
                        }
                        await _record_and_emit("execution_error", error_payload)
                        break
                else:
                    exec_limit = self.config.runpod.job_timeout_seconds
                    if now - in_progress_started_at >= exec_limit:
                        if not running.cancel_sent:
                            running.cancel_sent = True
                            try:
                                await self.runpod.cancel(runpod_job_id)
                            except Exception:
                                pass
                        error_payload = {
                            "prompt_id": prompt_id,
                            "exception_type": "TimeoutError",
                            "exception_message": f"RunPod job {runpod_job_id} timed out after {exec_limit:.0f}s of execution",
                            "traceback": [],
                        }
                        await _record_and_emit("execution_error", error_payload)
                        break

                stream_resp = await self.runpod.stream(runpod_job_id)
                last_rp_status = str(stream_resp.get("status", last_rp_status)).upper()
                chunks = stream_resp.get("stream") or []
                if in_progress_started_at is None and (last_rp_status == "IN_PROGRESS" or chunks):
                    in_progress_started_at = time.monotonic()

                for entry in chunks:
                    payload_chunk = entry.get("output") if isinstance(entry, dict) and "output" in entry else entry
                    if isinstance(payload_chunk, dict):
                        await _handle_chunk(payload_chunk)

                if last_rp_status in TERMINAL_RUNPOD_STATUSES:
                    # If aggregated output wasn't delivered via stream chunks, pull from /status
                    if not saw_terminal_chunk:
                        try:
                            st_resp = await self.runpod.status(runpod_job_id)
                            out = st_resp.get("output")
                            if isinstance(out, list):
                                for item in out:
                                    if isinstance(item, dict):
                                        await _handle_chunk(item)
                            elif isinstance(out, dict):
                                await _handle_chunk(out)
                            if st_resp.get("error") and error_payload is None:
                                error_payload = {
                                    "prompt_id": prompt_id,
                                    "exception_type": "RunPodWorkerError",
                                    "exception_message": str(st_resp["error"]),
                                    "traceback": [],
                                }
                                await _record_and_emit("execution_error", error_payload)
                        except Exception as exc:
                            logger.warning("Failed fetching final status for %s: %s", runpod_job_id, exc)

                    if last_rp_status == "CANCELLED" and not interrupted:
                        interrupted = True
                        await _record_and_emit(
                            "execution_interrupted",
                            {"prompt_id": prompt_id, "node_id": running.last_node_id, "executed": []},
                            broadcast=True,
                        )
                    elif last_rp_status in ("FAILED", "TIMED_OUT") and error_payload is None:
                        error_payload = {
                            "prompt_id": prompt_id,
                            "exception_type": f"RunPod{last_rp_status}",
                            "exception_message": f"RunPod job {runpod_job_id} ended with status {last_rp_status}",
                            "traceback": [],
                        }
                        await _record_and_emit("execution_error", error_payload)
                    break

                await asyncio.sleep(poll_interval)

        except asyncio.CancelledError:
            interrupted = True
            if running.runpod_job_id:
                try:
                    await self.runpod.cancel(running.runpod_job_id)
                except Exception:
                    pass
            raise
        except Exception as exc:
            logger.exception("Error executing prompt %s on RunPod", prompt_id)
            error_payload = {
                "prompt_id": prompt_id,
                "exception_type": type(exc).__name__,
                "exception_message": str(exc),
                "traceback": [],
            }
            await _record_and_emit("execution_error", error_payload)
        finally:
            # Ensure outputs are synced locally
            if running.outputs:
                await self.media.sync_outputs_from_volume(running.outputs)

            # Ensure lifecycle timestamps exist in status_messages for /api/jobs duration tracking
            if not saw_start_event:
                running.status_messages.insert(
                    0, ["execution_start", {"prompt_id": prompt_id, "timestamp": start_ts}]
                )
            if success and not any(m[0] == "execution_success" for m in running.status_messages):
                await _record_and_emit("execution_success", {"prompt_id": prompt_id})

            # Always send executing(node=None) so the frontend stops showing active node highlight
            await self.ws.send_json(
                "executing", {"node": None, "prompt_id": prompt_id}, client_id
            )

            status_dict = {
                "status_str": "success" if success else "error",
                "completed": bool(success),
                "messages": running.status_messages,
            }
            history_entry = {
                "prompt": list(queued.as_queue_tuple()),
                "outputs": running.outputs,
                "status": status_dict,
                "meta": running.meta,
            }
            self.history.save(prompt_id, history_entry)
