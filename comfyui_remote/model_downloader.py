"""Remote model downloader bridging ComfyUI's native Missing Models UI to RunPod.

When the user clicks Download / Download All / Retry / Pause / Resume / Cancel
inside ComfyUI's native Missing Models sidebar, Error Overlay, or Template Setup
dialog, `remote_host_bridge.js` routes those actions here instead of triggering
a local browser file download.

Downloads execute directly on a RunPod Serverless worker (`mode="download_model"`)
into `/runpod-volume/models/<directory>/<filename>` at datacenter speeds with
HTTP Range `.part` resume and live `/stream` byte progress relayed over SSE to
`window.__comfyDesktop2.onDownloadProgress(...)`. Once completed, the local S3
model cache is refreshed before emitting `completed`, so ComfyUI immediately
clears the missing-model indicator and makes the model usable in the graph.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from comfyui_remote.config import RemoteConfig, map_legacy_folder
from comfyui_remote.metadata_sync import MetadataSyncService
from comfyui_remote.runpod_client import RunPodClient, RunPodError
from comfyui_remote.runpod_control import RunPodControlClient
from comfyui_remote.storage import StorageBackend

logger = logging.getLogger(__name__)

ALLOWED_MODEL_HOST_SUFFIXES = (
    "huggingface.co",
    "hf.co",
    "civitai.com",
    "civitai.red",
)
ALLOWED_EXACT_MODEL_URLS = frozenset(
    {
        "https://huggingface.co/stabilityai/stable-zero123/resolve/main/stable_zero123.ckpt",
        "https://huggingface.co/TencentARC/T2I-Adapter/resolve/main/models/t2iadapter_depth_sd14v1.pth?download=true",
        "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth",
    }
)
TERMINAL_RUNPOD_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED", "TIMED_OUT"})
HELD_UI_STATUSES = frozenset({"pending", "downloading", "paused"})


def validate_model_url(url: str) -> urllib.parse.ParseResult:
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise ValueError(f"Unsupported model download URL: {url!r}")
    if cleaned in ALLOWED_EXACT_MODEL_URLS:
        return parsed
    host = parsed.hostname.lower()
    if host in ("127.0.0.1", "localhost") and os.environ.get("COMFY_REMOTE_ALLOW_LOCAL_MODEL_URL") == "1":
        return parsed
    if parsed.scheme != "https":
        raise ValueError(f"Only HTTPS model download URLs are allowed: {url!r}")
    if not any(host == suffix or host.endswith("." + suffix) for suffix in ALLOWED_MODEL_HOST_SUFFIXES):
        raise ValueError(
            f"Host '{host}' is not on the trusted model download allowlist "
            f"({', '.join(ALLOWED_MODEL_HOST_SUFFIXES)})."
        )
    return parsed


def sanitize_model_target(directory: str, filename: str) -> tuple[str, str, str]:
    """Return `(requested_dir, canonical_dir, normalized_rel_filename)` after strict traversal checks."""
    raw_dir = str(directory or "").strip().strip("/").replace("\\", "/")
    if not raw_dir or ".." in raw_dir.split("/") or raw_dir.startswith("."):
        raise ValueError(f"Invalid model directory: {directory!r}")
    canonical_dir = map_legacy_folder(raw_dir)
    if not re.match(r"^[A-Za-z0-9_.-]+$", canonical_dir):
        raise ValueError(f"Invalid model directory name: {canonical_dir!r}")

    raw_name = str(filename or "").strip().replace("\\", "/").lstrip("/")
    parts = [p for p in raw_name.split("/") if p]
    if not parts or any(p in (".", "..") or "\x00" in p for p in parts):
        raise ValueError(f"Invalid model filename: {filename!r}")
    rel_name = "/".join(parts)
    return raw_dir, canonical_dir, rel_name


@dataclass
class ModelDownloadJob:
    id: str
    url: str
    filename: str
    directory: str
    canonical_directory: str
    rel_filename: str
    status: str = "pending"  # pending | downloading | paused | completed | error | cancelled
    received_bytes: int = 0
    total_bytes: int | None = None
    progress: float | None = None
    speed_bps: float | None = None
    eta_seconds: float | None = None
    error: str | None = None
    runpod_job_id: str | None = None
    created_at: float = field(default_factory=time.time)
    started_monotonic: float = field(default_factory=time.monotonic)
    transfer_started_monotonic: float | None = None
    transfer_start_bytes: int = 0
    task: asyncio.Task[None] | None = field(default=None, repr=False)
    control_intent: str | None = None  # "pause" | "cancel" | None

    def update_transfer_metrics(self, received: int, total: int | None) -> None:
        now = time.monotonic()
        if self.transfer_started_monotonic is None:
            self.transfer_started_monotonic = now
            self.transfer_start_bytes = received
        elapsed = now - self.transfer_started_monotonic
        delta_bytes = max(0, received - self.transfer_start_bytes)
        if elapsed >= 0.4 and delta_bytes > 0:
            self.speed_bps = round(delta_bytes / elapsed, 1)
            if total and total > received and self.speed_bps > 0:
                self.eta_seconds = round((total - received) / self.speed_bps, 1)
            else:
                self.eta_seconds = 0.0
        self.received_bytes = received
        if total is not None:
            self.total_bytes = total
        if self.total_bytes and self.total_bytes > 0:
            self.progress = min(1.0, received / self.total_bytes)

    def to_progress_event(self) -> dict[str, Any]:
        """Serialize into the exact payload expected by ComfyUI's `onDownloadProgress`."""
        return {
            "id": self.id,
            "url": self.url,
            "filename": self.filename,
            "directory": self.directory,
            "canonicalDirectory": self.canonical_directory,
            "status": self.status,
            "receivedBytes": self.received_bytes,
            "totalBytes": self.total_bytes,
            "progress": self.progress,
            "speedBytesPerSec": self.speed_bps,
            "etaSeconds": self.eta_seconds,
            "elapsedSeconds": round(max(0.0, time.monotonic() - self.started_monotonic), 1),
            "error": self.error,
        }


class RemoteModelDownloader:
    """Orchestrates direct-to-volume model downloads via RunPod Serverless workers."""

    def __init__(
        self,
        config: RemoteConfig,
        storage: StorageBackend,
        runpod_client: RunPodClient,
        metadata: MetadataSyncService,
        control_client: RunPodControlClient | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.runpod = runpod_client
        self.metadata = metadata
        self.control = control_client
        self._jobs: dict[str, ModelDownloadJob] = {}
        self._key_to_job_id: dict[tuple[str, str], str] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._lock = asyncio.Lock()

    def reconfigure(
        self,
        config: RemoteConfig,
        storage: StorageBackend,
        runpod_client: RunPodClient,
        metadata: MetadataSyncService,
        control_client: RunPodControlClient | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.runpod = runpod_client
        self.metadata = metadata
        if control_client is not None:
            self.control = control_client

    async def stop(self) -> None:
        tasks = [j.task for j in self._jobs.values() if j.task is not None and not j.task.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _emit(self, job: ModelDownloadJob) -> None:
        payload = job.to_progress_event()
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                # Drop oldest event if a browser tab fell behind
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except Exception:
                    pass

    def list_held_downloads(self) -> list[dict[str, Any]]:
        """Return active or paused jobs for `window.__comfyDesktop2.listModelDownloads()`."""
        return [
            j.to_progress_event()
            for j in self._jobs.values()
            if j.status in HELD_UI_STATUSES
        ]

    def list_all_downloads(self) -> list[dict[str, Any]]:
        return [j.to_progress_event() for j in self._jobs.values()]

    async def get_status_summary(self) -> dict[str, Any]:
        """Return live download progress + RunPod worker cold-start state for the UI HUD."""
        all_jobs = list(self._jobs.values())
        active = [j for j in all_jobs if j.status in ("pending", "downloading")]
        paused = [j for j in all_jobs if j.status == "paused"]
        downloading = [j for j in all_jobs if j.status == "downloading"]
        pending = [j for j in all_jobs if j.status == "pending"]
        completed = [j for j in all_jobs if j.status == "completed"]
        errored = [j for j in all_jobs if j.status == "error"]

        elapsed = 0.0
        if active:
            earliest = min(j.started_monotonic for j in active)
            elapsed = round(max(0.0, time.monotonic() - earliest), 1)

        workers_summary: dict[str, int] | None = None
        gpu_types: list[str] = []
        warning: str | None = None
        phase = "idle"
        phase_message = ""
        phase_detail = ""

        if active or paused:
            if downloading:
                phase = "downloading"
                phase_message = f"Downloading {len(downloading)} model(s) directly onto RunPod volume"
                if pending:
                    phase_detail = f"{len(pending)} more queued in line."
            elif pending:
                phase = "queued"
                phase_message = f"Queued {len(pending)} model download(s) on RunPod Serverless…"
                phase_detail = "Waking a Serverless GPU worker — downloads stream directly at datacenter speed."
            else:
                phase = "paused"
                phase_message = f"{len(paused)} model download(s) paused"
                phase_detail = "Partial files are preserved on your RunPod volume for resume."

            if (
                pending
                and not downloading
                and self.control is not None
                and self.config.runpod.api_key
                and self.config.runpod.endpoint_id
            ):
                try:
                    winfo = await self.control.list_workers(self.config.runpod.endpoint_id)
                    workers_summary = winfo.get("summary") or {}
                    wlist = winfo.get("workers") or []
                    gpu_types = sorted({w["gpu_type"] for w in wlist if w.get("gpu_type")})
                    gpu_txt = f" on {', '.join(gpu_types)}" if gpu_types else ""
                    if workers_summary.get("running", 0) > 0:
                        phase = "running"
                        phase_message = f"RunPod worker active{gpu_txt} — starting model transfer…"
                        phase_detail = "Connected to remote host; byte progress will appear momentarily."
                    elif workers_summary.get("initializing", 0) > 0:
                        phase = "initializing"
                        phase_message = (
                            f"Cold-starting RunPod worker{gpu_txt} (loading container image)…"
                        )
                        phase_detail = (
                            "First boot of a new endpoint takes ~1–3 min to load the image; "
                            "once warm, models download at ~200–800 MB/s."
                        )
                    elif workers_summary.get("idle", 0) > 0:
                        phase = "queued"
                        phase_message = f"RunPod worker ready{gpu_txt} — dispatching download…"
                        phase_detail = "Container is ready and picking up the next queued model."
                    elif workers_summary.get("throttled", 0) > 0:
                        phase = "throttled"
                        dc = self.config.volume.region.upper() if self.config.volume.region else "your datacenter"
                        phase_message = f"Waiting for GPU capacity in {dc} (worker throttled)…"
                        phase_detail = "RunPod will start downloading as soon as a GPU slot opens."
                    if (
                        workers_summary.get("unhealthy", 0) > 0
                        and workers_summary.get("running", 0) == 0
                        and workers_summary.get("idle", 0) == 0
                    ):
                        warning = (
                            f"{workers_summary['unhealthy']} worker(s) became UNHEALTHY while starting. "
                            "Check your RunPod endpoint logs."
                        )
                except Exception as exc:
                    logger.debug("Model status worker poll skipped: %s", exc)

        return {
            "active_count": len(active),
            "downloading_count": len(downloading),
            "pending_count": len(pending),
            "paused_count": len(paused),
            "completed_count": len(completed),
            "error_count": len(errored),
            "elapsed_seconds": elapsed,
            "phase": phase,
            "phase_message": phase_message,
            "phase_detail": phase_detail,
            "warning": warning,
            "workers": workers_summary,
            "gpu_types": gpu_types,
            "downloads": [j.to_progress_event() for j in all_jobs],
        }

    def _find_job(self, ref: str) -> ModelDownloadJob | None:
        if ref in self._jobs:
            return self._jobs[ref]
        # ComfyUI's controlRef may pass the URL when jobId wasn't bound yet
        matches = [
            j
            for j in self._jobs.values()
            if j.url == ref and j.status in HELD_UI_STATUSES
        ]
        return matches[-1] if matches else None

    async def start_download(
        self,
        *,
        url: str,
        filename: str,
        directory: str,
        overwrite: bool = False,
    ) -> ModelDownloadJob:
        validate_model_url(url)
        req_dir, canonical_dir, rel_name = sanitize_model_target(directory, filename)
        target_key = (canonical_dir, rel_name)

        async with self._lock:
            existing_id = self._key_to_job_id.get(target_key)
            existing = self._jobs.get(existing_id) if existing_id else None
            if existing is not None:
                if existing.status in ("pending", "downloading") and existing.url == url:
                    return existing
                if existing.status == "paused" and existing.url == url:
                    await self._resume_locked(existing)
                    return existing

            job = ModelDownloadJob(
                id=f"mdl-{uuid.uuid4().hex[:12]}",
                url=url.strip(),
                filename=filename.strip(),
                directory=req_dir,
                canonical_directory=canonical_dir,
                rel_filename=rel_name,
                status="pending",
            )
            self._jobs[job.id] = job
            self._key_to_job_id[target_key] = job.id
            self._emit(job)
            job.task = asyncio.create_task(self._execute_download(job, resume=True, overwrite=overwrite))
            return job

    async def pause_download(self, ref: str) -> bool:
        async with self._lock:
            job = self._find_job(ref)
            if job is None or job.status not in ("pending", "downloading"):
                return False
            job.control_intent = "pause"
            rp_id = job.runpod_job_id
            task = job.task

        if rp_id and self.runpod.configured:
            try:
                await self.runpod.cancel(rp_id)
            except Exception as exc:
                logger.debug("Cancel on pause for RunPod job %s returned: %s", rp_id, exc)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        job.status = "paused"
        job.runpod_job_id = None
        self._emit(job)
        return True

    async def resume_download(self, ref: str) -> bool:
        async with self._lock:
            job = self._find_job(ref)
            if job is None or job.status != "paused":
                return False
            await self._resume_locked(job)
            return True

    async def _resume_locked(self, job: ModelDownloadJob) -> None:
        job.control_intent = None
        job.error = None
        job.status = "downloading" if job.received_bytes > 0 else "pending"
        self._emit(job)
        job.task = asyncio.create_task(self._execute_download(job, resume=True, overwrite=False))

    async def cancel_download(self, ref: str) -> bool:
        async with self._lock:
            job = self._find_job(ref)
            if job is None or job.status not in HELD_UI_STATUSES:
                return False
            job.control_intent = "cancel"
            rp_id = job.runpod_job_id
            task = job.task

        if rp_id and self.runpod.configured:
            try:
                await self.runpod.cancel(rp_id)
            except Exception as exc:
                logger.debug("Cancel RunPod job %s returned: %s", rp_id, exc)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        job.status = "cancelled"
        job.runpod_job_id = None
        self._emit(job)
        return True

    async def _refresh_model_inventory(self, canonical_dir: str) -> None:
        self.metadata.invalidate_model_cache()
        try:
            await self.metadata.get_model_filenames(canonical_dir)
        except Exception as exc:
            logger.warning("Post-download model cache refresh failed: %s", exc)

    async def _execute_download(
        self, job: ModelDownloadJob, *, resume: bool, overwrite: bool
    ) -> None:
        try:
            # 1. Zero-GPU shortcut: if the model already exists on the Network Volume,
            # just refresh the local S3 model cache and mark completed immediately!
            models_prefix = self.config.volume.models_prefix.strip("/")
            vol_key = (
                f"{models_prefix}/{job.canonical_directory}/{job.rel_filename}"
                if models_prefix
                else f"{job.canonical_directory}/{job.rel_filename}"
            )
            if not overwrite and self.storage.configured:
                try:
                    if await self.storage.exists(vol_key):
                        await self._refresh_model_inventory(job.canonical_directory)
                        job.status = "completed"
                        job.progress = 1.0
                        self._emit(job)
                        return
                except Exception as exc:
                    logger.debug("Pre-download existence check skipped for %s: %s", vol_key, exc)

            # 2. Local-volume mode (when running against a local filesystem volume without RunPod)
            if self.config.volume.local_volume_root and not self.runpod.configured:
                await self._download_to_local_volume(job, resume=resume, overwrite=overwrite)
                return

            # 3. Production mode: Worker Direct Download on RunPod Serverless
            if not self.runpod.configured:
                raise RuntimeError(
                    "RunPod Serverless endpoint is not configured. Complete Setup before downloading models."
                )

            await self._download_via_runpod_worker(job, resume=resume, overwrite=overwrite)

        except asyncio.CancelledError:
            if job.control_intent == "pause":
                job.status = "paused"
            elif job.control_intent == "cancel":
                job.status = "cancelled"
            self._emit(job)
            raise
        except Exception as exc:
            if job.control_intent in ("pause", "cancel"):
                return
            logger.warning("Model download %s (%s) failed: %s", job.id, job.filename, exc)
            job.status = "error"
            job.error = str(exc)
            job.runpod_job_id = None
            self._emit(job)

    async def _download_via_runpod_worker(
        self, job: ModelDownloadJob, *, resume: bool, overwrite: bool
    ) -> None:
        parsed = urllib.parse.urlparse(job.url)
        host = (parsed.hostname or "").lower()

        worker_input: dict[str, Any] = {
            "mode": "download_model",
            "url": job.url,
            "directory": job.canonical_directory,
            "filename": job.rel_filename,
            "resume": resume,
            "overwrite": overwrite,
        }
        if self.config.server.hf_token and (
            host == "huggingface.co" or host.endswith(".huggingface.co") or host == "hf.co"
        ):
            worker_input["hf_token"] = self.config.server.hf_token
        elif self.config.server.civitai_api_key and (
            host == "civitai.com" or host.endswith(".civitai.com") or host == "civitai.red"
        ):
            worker_input["civitai_token"] = self.config.server.civitai_api_key

        run_resp = await self.runpod.run(worker_input)
        rp_id = str(run_resp.get("id") or "")
        if not rp_id:
            raise RunPodError(f"RunPod /run did not return a job ID: {run_resp}")
        job.runpod_job_id = rp_id

        deadline = time.monotonic() + self.config.server.model_download_timeout_seconds
        completed = False

        while time.monotonic() < deadline:
            if job.control_intent in ("pause", "cancel"):
                return

            stream_resp = await self.runpod.stream(rp_id)
            rp_status = str(stream_resp.get("status") or "").upper()
            chunks = stream_resp.get("stream") or []

            for entry in chunks:
                payload = entry.get("output") if isinstance(entry, dict) and "output" in entry else entry
                if not isinstance(payload, dict):
                    continue
                kind = payload.get("kind")
                if kind == "download_progress":
                    rec = (
                        int(payload["received_bytes"])
                        if payload.get("received_bytes") is not None
                        else job.received_bytes
                    )
                    tot = (
                        int(payload["total_bytes"])
                        if payload.get("total_bytes") is not None
                        else job.total_bytes
                    )
                    job.update_transfer_metrics(rec, tot)
                    if payload.get("progress") is not None and job.progress is None:
                        job.progress = float(payload["progress"])
                    job.status = "downloading"
                    self._emit(job)
                elif kind == "download_complete":
                    if payload.get("received_bytes") is not None:
                        job.received_bytes = int(payload["received_bytes"])
                    if payload.get("total_bytes") is not None:
                        job.total_bytes = int(payload["total_bytes"])
                    job.progress = 1.0
                    completed = True
                elif kind == "error" or payload.get("error"):
                    raise RuntimeError(str(payload.get("error") or "Worker download failed"))

            if rp_status == "IN_PROGRESS" and job.status == "pending":
                job.status = "downloading"
                self._emit(job)

            if rp_status in TERMINAL_RUNPOD_STATUSES:
                if rp_status == "COMPLETED":
                    # Handle final output array if stream returned terminal summary directly
                    out = stream_resp.get("output")
                    if isinstance(out, list):
                        for item in out:
                            if isinstance(item, dict) and item.get("kind") == "download_complete":
                                if item.get("received_bytes") is not None:
                                    job.received_bytes = int(item["received_bytes"])
                                if item.get("total_bytes") is not None:
                                    job.total_bytes = int(item["total_bytes"])
                                completed = True
                    elif isinstance(out, dict) and out.get("kind") == "download_complete":
                        completed = True
                    completed = True
                    break
                if rp_status == "CANCELLED":
                    if job.control_intent == "pause":
                        job.status = "paused"
                    else:
                        job.status = "cancelled"
                    job.runpod_job_id = None
                    self._emit(job)
                    return
                err_msg = stream_resp.get("error") or f"RunPod download job ended with status {rp_status}"
                raise RuntimeError(str(err_msg))

            await asyncio.sleep(self.config.runpod.stream_poll_interval)

        if not completed:
            raise TimeoutError(
                f"Model download '{job.filename}' timed out after "
                f"{int(self.config.server.model_download_timeout_seconds)}s."
            )

        await self._refresh_model_inventory(job.canonical_directory)
        job.status = "completed"
        job.progress = 1.0
        job.runpod_job_id = None
        self._emit(job)

    async def _download_to_local_volume(
        self, job: ModelDownloadJob, *, resume: bool, overwrite: bool
    ) -> None:
        """Direct filesystem download used when `local_volume_root` is configured without RunPod."""
        assert self.config.volume.local_volume_root is not None
        vol_root = Path(self.config.volume.local_volume_root).expanduser().resolve()
        models_root = (vol_root / self.config.volume.models_prefix.strip("/")).resolve()
        target_path = (models_root / job.canonical_directory / job.rel_filename).resolve()
        if models_root not in target_path.parents:
            raise ValueError(f"Path escapes local models directory: {job.rel_filename!r}")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = target_path.with_name(f".{target_path.name}.part")

        if target_path.is_file() and not overwrite:
            size = target_path.stat().st_size
            job.received_bytes = size
            job.total_bytes = size
            job.progress = 1.0
            await self._refresh_model_inventory(job.canonical_directory)
            job.status = "completed"
            self._emit(job)
            return

        parsed = urllib.parse.urlparse(job.url)
        host = (parsed.hostname or "").lower()
        headers = {"User-Agent": "ComfyUI-Remote/1.0"}
        if self.config.server.hf_token and (
            host == "huggingface.co" or host.endswith(".huggingface.co") or host == "hf.co"
        ):
            headers["Authorization"] = f"Bearer {self.config.server.hf_token}"
        elif self.config.server.civitai_api_key and (
            host == "civitai.com" or host.endswith(".civitai.com") or host == "civitai.red"
        ):
            headers["Authorization"] = f"Bearer {self.config.server.civitai_api_key}"

        existing = part_path.stat().st_size if (resume and part_path.is_file()) else 0
        if existing > 0:
            headers["Range"] = f"bytes={existing}-"

        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=120)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(job.url, headers=headers, allow_redirects=True) as resp:
                if resp.status not in (200, 206):
                    raise RuntimeError(f"Model download failed with HTTP {resp.status}")
                resuming = resp.status == 206 and existing > 0
                mode = "ab" if resuming else "wb"
                received = existing if resuming else 0
                cl = resp.headers.get("Content-Length")
                total: int | None = None
                if resp.status == 206:
                    m_cr = re.search(r"/(\d+)$", resp.headers.get("Content-Range", ""))
                    if m_cr:
                        total = int(m_cr.group(1))
                    elif cl and cl.isdigit():
                        total = received + int(cl)
                elif cl and cl.isdigit():
                    total = int(cl)

                job.status = "downloading"
                job.received_bytes = received
                job.total_bytes = total
                job.progress = (received / total) if (total and total > 0) else None
                self._emit(job)

                last_emit = time.monotonic()
                with part_path.open(mode) as fh:
                    async for chunk in resp.content.iter_chunked(512 * 1024):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        received += len(chunk)
                        now = time.monotonic()
                        if (now - last_emit) >= 0.25:
                            last_emit = now
                            job.received_bytes = received
                            job.progress = (received / total) if (total and total > 0) else None
                            self._emit(job)

        os.replace(part_path, target_path)
        final_size = target_path.stat().st_size
        job.received_bytes = final_size
        job.total_bytes = final_size
        job.progress = 1.0
        await self._refresh_model_inventory(job.canonical_directory)
        job.status = "completed"
        self._emit(job)

    # --- HTTP / SSE Route Registration ---

    def add_routes(self, routes: web.RouteTableDef) -> None:
        @routes.post("/remote/models/download")
        async def start_model_download(request: web.Request) -> web.Response:
            try:
                body = await request.json()
            except Exception:
                return web.json_response({"error": "Invalid JSON body"}, status=400)
            url = str(body.get("url") or "").strip()
            filename = str(body.get("filename") or body.get("name") or "").strip()
            directory = str(body.get("directory") or "").strip()
            overwrite = bool(body.get("overwrite", False))
            if not url or not filename or not directory:
                return web.json_response(
                    {"error": "url, filename, and directory are required"},
                    status=400,
                )
            try:
                job = await self.start_download(
                    url=url,
                    filename=filename,
                    directory=directory,
                    overwrite=overwrite,
                )
                return web.json_response({"ok": True, **job.to_progress_event()})
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except Exception as exc:
                return web.json_response({"error": str(exc)}, status=502)

        @routes.get("/remote/models/downloads")
        async def list_model_downloads(request: web.Request) -> web.Response:
            include_all = request.rel_url.query.get("all") in ("1", "true", "yes")
            items = self.list_all_downloads() if include_all else self.list_held_downloads()
            return web.json_response(items)

        @routes.get("/remote/models/status")
        async def model_download_status(request: web.Request) -> web.Response:
            return web.json_response(await self.get_status_summary())

        @routes.post("/remote/models/downloads/{job_ref:.+}/pause")
        async def pause_model_download(request: web.Request) -> web.Response:
            ref = urllib.parse.unquote(request.match_info["job_ref"])
            ok = await self.pause_download(ref)
            return web.json_response({"ok": ok})

        @routes.post("/remote/models/downloads/{job_ref:.+}/resume")
        async def resume_model_download(request: web.Request) -> web.Response:
            ref = urllib.parse.unquote(request.match_info["job_ref"])
            ok = await self.resume_download(ref)
            return web.json_response({"ok": ok})

        @routes.post("/remote/models/downloads/{job_ref:.+}/cancel")
        async def cancel_model_download(request: web.Request) -> web.Response:
            ref = urllib.parse.unquote(request.match_info["job_ref"])
            ok = await self.cancel_download(ref)
            return web.json_response({"ok": ok})

        @routes.get("/remote/models/events")
        async def model_download_events(request: web.Request) -> web.StreamResponse:
            resp = web.StreamResponse(
                status=200,
                reason="OK",
                headers={
                    "Content-Type": "text/event-stream",
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )
            await resp.prepare(request)
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
            self._subscribers.add(queue)
            try:
                # Immediately replay any active/held downloads so newly opened tabs sync up
                for item in self.list_held_downloads():
                    await resp.write(f"data: {json.dumps(item)}\n\n".encode("utf-8"))
                while True:
                    try:
                        evt = await asyncio.wait_for(queue.get(), timeout=20.0)
                        await resp.write(f"data: {json.dumps(evt)}\n\n".encode("utf-8"))
                    except asyncio.TimeoutError:
                        await resp.write(b": heartbeat\n\n")
            except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
                pass
            finally:
                self._subscribers.discard(queue)
            return resp
