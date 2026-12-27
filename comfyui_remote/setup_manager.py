"""Multi-level Setup & Readiness Checklist Engine for ComfyUI Remote.

Evaluates 5 ordered readiness levels:
1. `runpod_api_key`       - RUNPOD_API_KEY configured & verified against RunPod API v2
2. `network_volume`       - Target Network Volume (by ID or name) exists on RunPod
3. `s3_credentials`       - RunPod S3 API keys configured & verified against the volume
4. `serverless_endpoint`  - Serverless endpoint configured, reachable & volume-attached
5. `metadata_sync`        - Worker `_meta/object_info.json` synced locally

Provides dynamic live option loaders (zero hardcoded RunPod datacenters/GPUs),
atomic `.env` persistence (`0600`), and live server reconfiguration without restarts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from aiohttp import web

from comfyui_remote.config import (
    DEFAULT_GPU_POOLS,
    DEFAULT_VOLUME_REGION,
    DEFAULT_WORKER_IMAGE,
    RemoteConfig,
    VolumeS3Config,
)
from comfyui_remote.image_check import GhcrImageChecker, parse_ghcr_image, short_digest
from comfyui_remote.metadata_sync import MetadataSyncService
from comfyui_remote.operations import OperationsStore
from comfyui_remote.runpod_client import RunPodClient, RunPodError
from comfyui_remote.runpod_control import RunPodControlClient, build_serverless_gpu_pools
from comfyui_remote.storage import RunPodS3Storage, StorageBackend

logger = logging.getLogger(__name__)

_ENV_KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 6:
        return "****"
    return f"{value[:3]}****{value[-4:]}"


def _format_env_value(value: str) -> str:
    if not value:
        return ""
    if any(ch in value for ch in (' ', '#', '"', "'", "\n", "\r", "$")):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    return value


def persist_env_updates(env_path: Path, updates: dict[str, str]) -> Path:
    """Atomically update keys in `.env` (preserving comments/other vars) with 0600 permissions."""
    env_path = env_path.expanduser().resolve()
    env_path.parent.mkdir(parents=True, exist_ok=True)

    existing_lines: list[str] = []
    if env_path.is_file():
        existing_lines = env_path.read_text(encoding="utf-8").splitlines()

    remaining = dict(updates)
    new_lines: list[str] = []
    for line in existing_lines:
        m = _ENV_KEY_RE.match(line)
        if m and m.group(1) in remaining:
            key = m.group(1)
            val = remaining.pop(key)
            new_lines.append(f"{key}={_format_env_value(val)}")
        else:
            new_lines.append(line)

    for key, val in remaining.items():
        new_lines.append(f"{key}={_format_env_value(val)}")

    content = "\n".join(new_lines) + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(env_path.parent), prefix=".env_tmp_")
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, env_path)
        os.chmod(env_path, 0o600)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

    for key, val in updates.items():
        os.environ[key] = val

    return env_path


def remove_env_keys(env_path: Path, keys: Iterable[str]) -> Path:
    """Atomically remove specific keys from `.env` (preserving comments/other vars) with 0600 permissions."""
    key_set = {k.strip() for k in keys if k and k.strip()}
    if not key_set:
        return env_path.expanduser().resolve()

    env_path = env_path.expanduser().resolve()
    if env_path.is_file():
        existing_lines = env_path.read_text(encoding="utf-8").splitlines()
        new_lines = [
            line
            for line in existing_lines
            if not ((m := _ENV_KEY_RE.match(line)) and m.group(1) in key_set)
        ]
        content = ("\n".join(new_lines) + "\n") if new_lines else ""
        fd, tmp = tempfile.mkstemp(dir=str(env_path.parent), prefix=".env_tmp_")
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.replace(tmp, env_path)
            os.chmod(env_path, 0o600)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    for key in key_set:
        os.environ.pop(key, None)

    return env_path


class SetupManager:
    """Orchestrates readiness checks, dynamic RunPod options, and step-by-step UI setup."""

    STEP_ORDER = (
        "runpod_api_key",
        "network_volume",
        "s3_credentials",
        "serverless_endpoint",
        "metadata_sync",
    )

    def __init__(
        self,
        get_config: Callable[[], RemoteConfig],
        get_storage: Callable[[], StorageBackend],
        get_runpod: Callable[[], RunPodClient],
        get_control: Callable[[], RunPodControlClient],
        get_metadata: Callable[[], MetadataSyncService],
        on_reconfigure: Callable[[dict[str, Any]], Awaitable[None]],
        on_soft_reboot: Callable[[], Awaitable[None]] | None = None,
        storage_probe_factory: Callable[[VolumeS3Config], StorageBackend] | None = None,
        image_checker: GhcrImageChecker | None = None,
        ops_store: OperationsStore | None = None,
    ) -> None:
        self._get_config = get_config
        self._get_storage = get_storage
        self._get_runpod = get_runpod
        self._get_control = get_control
        self._get_metadata = get_metadata
        self._on_reconfigure = on_reconfigure
        self._on_soft_reboot = on_soft_reboot
        self._storage_probe_factory = storage_probe_factory or RunPodS3Storage
        self._image_checker = image_checker or GhcrImageChecker()
        self._ops = ops_store
        self._introspect_progress: dict[str, Any] = {
            "active": False,
            "action": None,
            "phase": "idle",
            "percent": 0,
            "message": "",
            "detail": "",
            "warning": None,
            "job_id": None,
            "job_status": None,
            "started_at": None,
            "elapsed_seconds": 0.0,
            "workers": None,
        }

    async def close(self) -> None:
        await self._image_checker.close()

    def _image_state_path(self) -> Path:
        return self._get_config().server.data_dir / "endpoint_image.json"

    def _read_endpoint_image_state(self, endpoint_id: str) -> dict[str, Any] | None:
        path = self._image_state_path()
        if not endpoint_id or not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get(endpoint_id), dict):
                return dict(data[endpoint_id])
        except Exception as exc:
            logger.debug("Could not read %s: %s", path, exc)
        return None

    def _record_endpoint_image_state(
        self,
        *,
        endpoint_id: str,
        image: str,
        repository: str,
        tag: str,
        digest: str,
    ) -> None:
        if not endpoint_id or not digest:
            return
        path = self._image_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        existing: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}
        existing[endpoint_id] = {
            "image": image,
            "repository": repository,
            "tag": tag,
            "digest": digest,
            "updated_at": int(time.time()),
        }
        try:
            path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
        except OSError as exc:
            logger.warning("Failed writing %s: %s", path, exc)

    async def _evaluate_image_update(
        self,
        *,
        cfg: RemoteConfig,
        ep_match: dict[str, Any] | None,
        local_vol_mode: bool,
        endpoint_ok: bool,
        force_check: bool = False,
    ) -> dict[str, Any]:
        skipped: dict[str, Any] = {
            "status": "skipped",
            "needs_prompt": False,
            "repository": None,
            "tag": None,
            "current_image": None,
            "deployed_digest": None,
            "deployed_short": None,
            "latest_digest": None,
            "latest_short": None,
            "pinned_target_image": None,
            "endpoint_id": cfg.runpod.endpoint_id or None,
        }
        if local_vol_mode or not endpoint_ok or not cfg.runpod.endpoint_id:
            return skipped

        ep_image = str((ep_match or {}).get("image") or cfg.runpod.default_worker_image or "").strip()
        parsed = parse_ghcr_image(ep_image)
        if parsed is None:
            return {**skipped, "current_image": ep_image or None}

        saved = self._read_endpoint_image_state(cfg.runpod.endpoint_id) or {}
        track_tag = parsed.tag or str(saved.get("tag") or "latest")
        deployed_digest = parsed.pinned_digest or (
            str(saved.get("digest")).strip().lower() if saved.get("digest") else None
        )

        latest_digest = await self._image_checker.fetch_latest_digest(
            parsed.repository, track_tag, force=force_check
        )
        if not latest_digest:
            return {
                **skipped,
                "repository": parsed.base_ref,
                "tag": track_tag,
                "current_image": ep_image,
                "deployed_digest": deployed_digest,
                "deployed_short": short_digest(deployed_digest),
            }

        if deployed_digest and deployed_digest == latest_digest:
            status = "up_to_date"
            needs_prompt = False
        elif deployed_digest:
            status = "update_available"
            needs_prompt = True
        else:
            status = "unpinned"
            needs_prompt = True

        return {
            "status": status,
            "needs_prompt": needs_prompt,
            "repository": parsed.base_ref,
            "tag": track_tag,
            "current_image": ep_image,
            "deployed_digest": deployed_digest,
            "deployed_short": short_digest(deployed_digest),
            "latest_digest": latest_digest,
            "latest_short": short_digest(latest_digest),
            "pinned_target_image": parsed.pinned_ref(latest_digest),
            "endpoint_id": cfg.runpod.endpoint_id,
        }

    def _safe_config_summary(self) -> dict[str, Any]:
        cfg = self._get_config()
        return {
            "has_api_key": bool(cfg.runpod.api_key),
            "api_key_masked": mask_secret(cfg.runpod.api_key),
            "endpoint_id": cfg.runpod.endpoint_id,
            "default_worker_image": cfg.runpod.default_worker_image,
            "job_timeout_seconds": int(cfg.runpod.job_timeout_seconds),
            "queue_timeout_seconds": int(cfg.runpod.queue_timeout_seconds),
            "volume_id": cfg.volume.volume_id,
            "volume_name": cfg.volume.volume_name,
            "volume_region": cfg.volume.region,
            "s3_endpoint_url": cfg.volume.endpoint_url,
            "has_s3_keys": bool(cfg.volume.access_key and cfg.volume.secret_key),
            "s3_access_key_masked": mask_secret(cfg.volume.access_key),
            "local_volume_mode": bool(cfg.volume.local_volume_root),
            "env_file": str(cfg.server.env_file_path),
        }

    async def evaluate_status(self, *, force_image_check: bool = False) -> dict[str, Any]:
        """Run all 5 setup checks in dependency order and return a structured checklist."""
        cfg = self._get_config()
        storage = self._get_storage()
        runpod = self._get_runpod()
        control = self._get_control()
        metadata = self._get_metadata()

        steps: list[dict[str, Any]] = []
        local_vol_mode = bool(cfg.volume.local_volume_root)

        # --- Level 1: RunPod API Key ---
        api_key_ok = False
        cached_volumes: list[dict[str, Any]] = []
        if not cfg.runpod.api_key:
            steps.append(
                {
                    "id": "runpod_api_key",
                    "level": 1,
                    "title": "RunPod API Key",
                    "status": "missing",
                    "message": "RUNPOD_API_KEY is not configured.",
                    "details": {},
                }
            )
        else:
            try:
                cached_volumes = await control.list_network_volumes()
                api_key_ok = True
                steps.append(
                    {
                        "id": "runpod_api_key",
                        "level": 1,
                        "title": "RunPod API Key",
                        "status": "ok",
                        "message": "RunPod API key verified.",
                        "details": {"masked": mask_secret(cfg.runpod.api_key)},
                    }
                )
            except Exception as exc:
                steps.append(
                    {
                        "id": "runpod_api_key",
                        "level": 1,
                        "title": "RunPod API Key",
                        "status": "error",
                        "message": f"RunPod API key validation failed: {exc}",
                        "details": {},
                    }
                )

        # --- Level 2: Network Volume ---
        volume_ok = False
        matched_volume: dict[str, Any] | None = None
        if local_vol_mode:
            volume_ok = True
            steps.append(
                {
                    "id": "network_volume",
                    "level": 2,
                    "title": "Persistent Network Volume",
                    "status": "ok",
                    "message": f"Using local volume root: {cfg.volume.local_volume_root}",
                    "details": {"mode": "local_volume"},
                }
            )
        elif not api_key_ok:
            steps.append(
                {
                    "id": "network_volume",
                    "level": 2,
                    "title": "Persistent Network Volume",
                    "status": "blocked",
                    "message": "Configure a valid RunPod API key first.",
                    "details": {},
                }
            )
        else:
            target_id = cfg.volume.volume_id.strip()
            target_name = cfg.volume.volume_name.strip()
            for v in cached_volumes:
                if target_id and v["id"] == target_id:
                    matched_volume = v
                    break
            if matched_volume is None and target_name:
                for v in cached_volumes:
                    if v["name"].lower() == target_name.lower():
                        matched_volume = v
                        break

            if matched_volume is not None and target_id == matched_volume["id"]:
                volume_ok = True
                steps.append(
                    {
                        "id": "network_volume",
                        "level": 2,
                        "title": "Persistent Network Volume",
                        "status": "ok",
                        "message": (
                            f"Network volume '{matched_volume['name']}' "
                            f"({matched_volume['size']} GB, {matched_volume['data_center']}) is ready."
                        ),
                        "details": {"volume": matched_volume},
                    }
                )
            elif matched_volume is not None and not target_id:
                # Matched by name, needs selection/save of volume_id
                steps.append(
                    {
                        "id": "network_volume",
                        "level": 2,
                        "title": "Persistent Network Volume",
                        "status": "missing",
                        "message": (
                            f"Found existing volume '{matched_volume['name']}' ({matched_volume['id']}). "
                            "Confirm to bind it to your configuration."
                        ),
                        "details": {"suggested_volume": matched_volume},
                    }
                )
            else:
                missing_label = target_name or target_id
                msg = (
                    f"Network volume '{missing_label}' does not exist on your RunPod account."
                    if missing_label
                    else "No RunPod Network Volume is configured yet."
                )
                steps.append(
                    {
                        "id": "network_volume",
                        "level": 2,
                        "title": "Persistent Network Volume",
                        "status": "missing",
                        "message": msg,
                        "details": {
                            "requested_name": target_name,
                            "requested_id": target_id,
                            "existing_count": len(cached_volumes),
                        },
                    }
                )

        # --- Level 3: S3 Storage Credentials ---
        s3_ok = False
        if local_vol_mode:
            s3_ok = True
            steps.append(
                {
                    "id": "s3_credentials",
                    "level": 3,
                    "title": "Volume S3 Credentials",
                    "status": "ok",
                    "message": "Local volume backend active (S3 keys not required).",
                    "details": {"mode": "local_volume"},
                }
            )
        elif not volume_ok:
            steps.append(
                {
                    "id": "s3_credentials",
                    "level": 3,
                    "title": "Volume S3 Credentials",
                    "status": "blocked",
                    "message": "Configure or create your Network Volume first.",
                    "details": {},
                }
            )
        elif not (cfg.volume.access_key and cfg.volume.secret_key):
            steps.append(
                {
                    "id": "s3_credentials",
                    "level": 3,
                    "title": "Volume S3 Credentials",
                    "status": "missing",
                    "message": "RunPod S3 Access Key & Secret Key are required to list models and transfer images at $0 GPU cost.",
                    "details": {
                        "endpoint_url": cfg.volume.endpoint_url,
                        "volume_id": cfg.volume.volume_id,
                    },
                }
            )
        else:
            health = await storage.health_check()
            if health.get("ok"):
                s3_ok = True
                steps.append(
                    {
                        "id": "s3_credentials",
                        "level": 3,
                        "title": "Volume S3 Credentials",
                        "status": "ok",
                        "message": f"Connected to S3 volume at {cfg.volume.endpoint_url}.",
                        "details": health,
                    }
                )
            else:
                steps.append(
                    {
                        "id": "s3_credentials",
                        "level": 3,
                        "title": "Volume S3 Credentials",
                        "status": "error",
                        "message": f"S3 connection failed: {health.get('error', 'Unknown error')}",
                        "details": health,
                    }
                )

        # --- Level 4: Serverless Endpoint ---
        endpoint_ok = False
        ep_match: dict[str, Any] | None = None
        control_list_ok = False
        if not api_key_ok or not volume_ok:
            # Even when the volume is missing, still query endpoints once so drift
            # detection can report a deleted endpoint in the same dialog.
            if api_key_ok and cfg.runpod.endpoint_id:
                try:
                    all_eps = await control.list_endpoints()
                    control_list_ok = True
                    ep_match = next(
                        (ep for ep in all_eps if ep["id"] == cfg.runpod.endpoint_id), None
                    )
                except Exception as exc:
                    logger.debug("Could not list endpoints via control API: %s", exc)
            steps.append(
                {
                    "id": "serverless_endpoint",
                    "level": 4,
                    "title": "Serverless GPU Endpoint",
                    "status": "blocked",
                    "message": "Complete API key and Network Volume setup first.",
                    "details": {},
                }
            )
        elif not cfg.runpod.endpoint_id:
            steps.append(
                {
                    "id": "serverless_endpoint",
                    "level": 4,
                    "title": "Serverless GPU Endpoint",
                    "status": "missing",
                    "message": "No RunPod Serverless endpoint is configured yet.",
                    "details": {},
                }
            )
        else:
            try:
                all_eps = await control.list_endpoints()
                control_list_ok = True
                for ep in all_eps:
                    if ep["id"] == cfg.runpod.endpoint_id:
                        ep_match = ep
                        break
            except Exception as exc:
                logger.debug("Could not list endpoints via control API: %s", exc)

            if control_list_ok and ep_match is None:
                # RunPod's inference `/health` can continue returning HTTP 200 briefly
                # for deleted endpoints; trust the authoritative Control API list.
                steps.append(
                    {
                        "id": "serverless_endpoint",
                        "level": 4,
                        "title": "Serverless GPU Endpoint",
                        "status": "missing",
                        "message": (
                            f"Configured Serverless endpoint '{cfg.runpod.endpoint_id}' was not found on "
                            "your RunPod account (it may have been deleted). Create a new endpoint or select an existing one."
                        ),
                        "details": {"deleted_endpoint_id": cfg.runpod.endpoint_id},
                    }
                )
            else:
                try:
                    ep_health = await runpod.health()
                    vol_warning = None
                    if (
                        ep_match is not None
                        and cfg.volume.volume_id
                        and ep_match.get("network_volume_id")
                        and ep_match["network_volume_id"] != cfg.volume.volume_id
                    ):
                        vol_warning = (
                            f"Endpoint mounts volume '{ep_match['network_volume_id']}' "
                            f"instead of configured volume '{cfg.volume.volume_id}'."
                        )
                    endpoint_ok = True
                    steps.append(
                        {
                            "id": "serverless_endpoint",
                            "level": 4,
                            "title": "Serverless GPU Endpoint",
                            "status": "ok",
                            "message": (
                                f"Serverless endpoint '{ep_match['name'] if ep_match else cfg.runpod.endpoint_id}' is reachable."
                                + (f" Warning: {vol_warning}" if vol_warning else "")
                            ),
                            "details": {
                                "endpoint": ep_match,
                                "health": ep_health,
                                "volume_warning": vol_warning,
                            },
                        }
                    )
                except Exception as exc:
                    steps.append(
                        {
                            "id": "serverless_endpoint",
                            "level": 4,
                            "title": "Serverless GPU Endpoint",
                            "status": "error",
                            "message": f"Serverless endpoint '{cfg.runpod.endpoint_id}' check failed: {exc}",
                            "details": {"endpoint": ep_match},
                        }
                    )

        # --- Cloud-vs-Local Deployment Drift Detection ---
        drift = self._compute_drift(
            cfg=cfg,
            metadata=metadata,
            local_vol_mode=local_vol_mode,
            api_key_ok=api_key_ok,
            volume_ok=volume_ok,
            control_endpoints_ok=control_list_ok,
            ep_match=ep_match,
        )

        # --- GHCR Worker Image Digest Check ---
        image_update = await self._evaluate_image_update(
            cfg=cfg,
            ep_match=ep_match,
            local_vol_mode=local_vol_mode,
            endpoint_ok=endpoint_ok,
            force_check=force_image_check,
        )

        # --- Level 5: Worker Node Schema Sync ---
        meta_ok = False
        binding = metadata.get_source_binding() or {}
        bound_vol = str(binding.get("volume_id") or "").strip()
        snapshot_matches_volume = metadata.has_remote_snapshot(
            expected_volume_id=None if local_vol_mode else cfg.volume.volume_id
        )
        # If local cache has no provenance file (legacy upgrade), only trust it when
        # the configured volume itself isn't drifted/replaced.
        if (
            snapshot_matches_volume
            and not local_vol_mode
            and not bound_vol
            and drift["flags"]["clear_meta_cache"]
        ):
            snapshot_matches_volume = False

        if not s3_ok or not endpoint_ok:
            steps.append(
                {
                    "id": "metadata_sync",
                    "level": 5,
                    "title": "Node Schema & Metadata Sync",
                    "status": "blocked",
                    "message": "Configure S3 storage and Serverless endpoint first.",
                    "details": {},
                }
            )
        elif snapshot_matches_volume:
            meta_ok = True
            manifest = metadata.get_manifest() or {}
            steps.append(
                {
                    "id": "metadata_sync",
                    "level": 5,
                    "title": "Node Schema & Metadata Sync",
                    "status": "ok",
                    "message": f"Synced {manifest.get('node_count', 'remote')} node definitions.",
                    "details": {"manifest": manifest, "source_binding": binding or None},
                }
            )
        else:
            # Check if _meta/object_info.json already exists on volume for zero-GPU sync
            meta_prefix = cfg.volume.meta_prefix
            meta_key = f"{meta_prefix}/object_info.json" if meta_prefix else "object_info.json"
            volume_has_meta = False
            try:
                volume_has_meta = await storage.exists(meta_key)
            except Exception:
                volume_has_meta = False

            steps.append(
                {
                    "id": "metadata_sync",
                    "level": 5,
                    "title": "Node Schema & Metadata Sync",
                    "status": "missing",
                    "message": (
                        "Remote node metadata exists on your volume — click Sync (0 GPU cost)."
                        if volume_has_meta
                        else "Run a one-time Introspection job to load your worker's nodes and custom extensions."
                    ),
                    "details": {"volume_has_meta": volume_has_meta},
                }
            )

        ready = all(s["status"] == "ok" for s in steps)
        first_incomplete = next((s["id"] for s in steps if s["status"] != "ok"), None)
        completed_count = sum(1 for s in steps if s["status"] == "ok")

        active_rollout = (
            self._ops.get_active_rollout(cfg.runpod.endpoint_id)
            if self._ops is not None and cfg.runpod.endpoint_id
            else None
        )
        return {
            "ready": ready,
            "current_step": first_incomplete,
            "completed_count": completed_count,
            "total_steps": len(steps),
            "steps": steps,
            "drift": drift,
            "image_update": image_update,
            "active_rollout": active_rollout,
            "config": self._safe_config_summary(),
        }

    @staticmethod
    def _compute_drift(
        *,
        cfg: RemoteConfig,
        metadata: MetadataSyncService,
        local_vol_mode: bool,
        api_key_ok: bool,
        volume_ok: bool,
        control_endpoints_ok: bool,
        ep_match: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Compare local deployment bindings & `_meta` cache against live RunPod state."""
        items: list[dict[str, Any]] = []
        clear_volume = False
        clear_endpoint = False
        clear_meta_cache = False

        if local_vol_mode or not api_key_ok:
            return {
                "detected": False,
                "items": [],
                "flags": {
                    "clear_volume": False,
                    "clear_endpoint": False,
                    "clear_meta_cache": False,
                },
                "clears": [],
                "preserves": [],
            }

        target_vol_id = cfg.volume.volume_id.strip()
        target_ep_id = cfg.runpod.endpoint_id.strip()

        if target_vol_id and not volume_ok:
            clear_volume = True
            items.append(
                {
                    "kind": "volume_missing",
                    "configured": target_vol_id,
                    "label": f"Network Volume '{target_vol_id}' no longer exists on RunPod.",
                }
            )

        if target_ep_id and control_endpoints_ok and ep_match is None:
            clear_endpoint = True
            items.append(
                {
                    "kind": "endpoint_missing",
                    "configured": target_ep_id,
                    "label": f"Serverless Endpoint '{target_ep_id}' no longer exists on RunPod.",
                }
            )
        elif (
            target_vol_id
            and volume_ok
            and ep_match is not None
            and ep_match.get("network_volume_id")
            and ep_match["network_volume_id"] != target_vol_id
        ):
            clear_endpoint = True
            items.append(
                {
                    "kind": "volume_endpoint_mismatch",
                    "configured": target_ep_id,
                    "mounted_volume_id": ep_match["network_volume_id"],
                    "label": (
                        f"Serverless Endpoint '{target_ep_id}' mounts volume "
                        f"'{ep_match['network_volume_id']}' instead of '{target_vol_id}'."
                    ),
                }
            )

        if metadata.has_cached_deployment_meta():
            binding = metadata.get_source_binding() or {}
            bound_vol = str(binding.get("volume_id") or "").strip()
            bound_ep = str(binding.get("endpoint_id") or "").strip()
            stale_reason: str | None = None

            if clear_volume:
                stale_reason = (
                    f"Local node & model cache belongs to missing volume '{bound_vol or target_vol_id}'."
                )
            elif bound_vol and target_vol_id and bound_vol != target_vol_id:
                stale_reason = (
                    f"Local node & model cache belongs to volume '{bound_vol}', not '{target_vol_id}'."
                )
            elif clear_endpoint and bound_ep and bound_ep == target_ep_id:
                stale_reason = (
                    f"Local node & model cache belongs to missing endpoint '{bound_ep}'."
                )

            if stale_reason:
                clear_meta_cache = True
                items.append(
                    {
                        "kind": "meta_cache_stale",
                        "cached_volume_id": bound_vol or None,
                        "cached_endpoint_id": bound_ep or None,
                        "label": stale_reason,
                    }
                )

        clears: list[str] = []
        if clear_volume:
            clears.append(f"Selected volume ID ({target_vol_id})")
        if clear_endpoint:
            clears.append(f"Selected endpoint ID ({target_ep_id})")
        if clear_meta_cache:
            clears.append("Cached node schemas, custom JS bundle & model list")

        preserves: list[str] = ["RunPod API key"]
        if cfg.volume.access_key and cfg.volume.secret_key:
            preserves.append("S3 access & secret keys")
        if cfg.volume.volume_name or cfg.volume.region or cfg.runpod.default_worker_image:
            preserves.append("Pre-fill hints (volume name, region, worker image)")
        preserves.append("Saved workflows, settings & run history")

        return {
            "detected": bool(items),
            "items": items,
            "flags": {
                "clear_volume": clear_volume,
                "clear_endpoint": clear_endpoint,
                "clear_meta_cache": clear_meta_cache,
            },
            "clears": clears,
            "preserves": preserves,
        }

    # --- Dynamic Option Loaders (RunPod API v2 live catalog) ---

    async def get_volume_options(self) -> dict[str, Any]:
        control = self._get_control()
        cfg = self._get_config()
        datacenters = await control.list_datacenters()
        volumes = await control.list_network_volumes()
        default_dc = (cfg.volume.region or DEFAULT_VOLUME_REGION).upper()
        return {
            "datacenters": datacenters,
            "existing_volumes": volumes,
            "suggested_name": cfg.volume.volume_name or "comfyui-models",
            "default_data_center": default_dc,
            "default_size_gb": 50,
            "min_size_gb": 10,
            "max_size_gb": 4000,
        }

    @staticmethod
    def _select_default_gpu_pools(gpu_pools: list[dict[str, Any]]) -> list[str]:
        """Choose a resilient multi-pool default (24-32 GB) available in the volume datacenter."""
        compatible = [p for p in gpu_pools if p.get("available_in_volume_dc")]
        if not compatible:
            return []
        avail_ids = {p["pool"] for p in compatible}
        preferred = [pid for pid in DEFAULT_GPU_POOLS if pid in avail_ids]
        if preferred:
            return preferred
        # Fallback for datacenters without ADA_24 / AMPERE_24 / ADA_32_PRO:
        # prefer up to 2 compatible 24+ GB pools, else best available pools
        vram24 = [p["pool"] for p in compatible if int(p.get("memory_gb") or 0) >= 24]
        if vram24:
            return vram24[:2]
        return [p["pool"] for p in compatible[:2]]

    async def get_endpoint_options(self) -> dict[str, Any]:
        control = self._get_control()
        cfg = self._get_config()
        gpus = await control.list_gpus()
        datacenters = await control.list_datacenters()
        endpoints = await control.list_endpoints()

        vol_dc = (cfg.volume.region or DEFAULT_VOLUME_REGION).upper()
        gpu_pools = build_serverless_gpu_pools(gpus, volume_data_center=vol_dc)
        default_gpu_pools = self._select_default_gpu_pools(gpu_pools)

        # Keep filtered Serverless-eligible individual GPUs for backwards compatibility / details
        enriched_gpus = []
        for gpu in gpus:
            if not gpu.get("serverless_eligible"):
                continue
            dc_map = gpu.get("dc_availability") or {}
            dc_avail = dc_map.get(vol_dc, "NONE") if vol_dc else gpu.get("availability", "NONE")
            in_vol_dc = dc_avail != "NONE"
            enriched_gpus.append(
                {
                    **gpu,
                    "volume_dc_availability": dc_avail,
                    "available_in_volume_dc": in_vol_dc,
                }
            )

        return {
            "gpu_pools": gpu_pools,
            "gpus": enriched_gpus,
            "datacenters": datacenters,
            "existing_endpoints": endpoints,
            "volume_id": cfg.volume.volume_id,
            "volume_data_center": vol_dc,
            "default_worker_image": cfg.runpod.default_worker_image or DEFAULT_WORKER_IMAGE,
            "defaults": {
                "name": "comfyui-remote-worker",
                "gpu_pools": default_gpu_pools,
                "min_workers": 0,
                "max_workers": 1,
                "idle_timeout": 120,
                "execution_timeout": int(cfg.runpod.job_timeout_seconds),
                "container_disk_gb": 20,
                "gpu_count": 1,
                "flashboot_options": ["OFF", "FLASHBOOT", "PRIORITY_FLASHBOOT"],
            },
        }

    # --- Step Action Handlers ---

    async def apply_api_key(self, api_key: str) -> dict[str, Any]:
        key = api_key.strip()
        if not key:
            raise ValueError("RunPod API key cannot be empty.")
        control = self._get_control()
        await control.validate_api_key(key)
        cfg = self._get_config()
        persist_env_updates(cfg.server.env_file_path, {"RUNPOD_API_KEY": key})
        await self._on_reconfigure({"runpod": {"api_key": key}})
        return await self.evaluate_status()

    async def apply_volume(self, body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "select").lower()
        control = self._get_control()
        cfg = self._get_config()

        if action == "create":
            name = str(body.get("name") or "").strip()
            data_center = str(body.get("data_center") or body.get("dataCenter") or "").strip()
            volume_type = str(body.get("type") or "").strip() or None
            try:
                size = int(body.get("size", 50))
            except (TypeError, ValueError) as exc:
                raise ValueError("Volume size must be an integer (in GB).") from exc
            if not name:
                raise ValueError("Volume name is required.")
            if not data_center:
                raise ValueError("Datacenter is required.")
            if size < 10:
                raise ValueError("Volume size must be at least 10 GB.")

            vol = await control.create_network_volume(
                name=name, size=size, data_center=data_center, volume_type=volume_type
            )
        elif action == "select":
            vol_id = str(body.get("volume_id") or "").strip()
            if not vol_id:
                raise ValueError("volume_id is required when selecting an existing volume.")
            volumes = await control.list_network_volumes()
            vol = next((v for v in volumes if v["id"] == vol_id), None)
            if vol is None:
                raise ValueError(f"Network volume '{vol_id}' was not found on your RunPod account.")
        else:
            raise ValueError(f"Unsupported volume action: {action!r}")

        prev_vol_id = cfg.volume.volume_id.strip()
        region = vol["data_center"].lower() if vol.get("data_center") else cfg.volume.region
        s3_url = f"https://s3api-{region}.runpod.io" if region else ""
        persist_env_updates(
            cfg.server.env_file_path,
            {
                "RUNPOD_VOLUME_ID": vol["id"],
                "RUNPOD_VOLUME_NAME": vol["name"],
                "RUNPOD_VOLUME_REGION": region,
            },
        )
        if prev_vol_id != vol["id"]:
            self._get_metadata().clear_deployment_cache()
        await self._on_reconfigure(
            {
                "volume": {
                    "volume_id": vol["id"],
                    "volume_name": vol["name"],
                    "region": region,
                    "endpoint_url": s3_url,
                }
            }
        )
        status = await self.evaluate_status()
        return {"volume": vol, **status}

    async def apply_s3_keys(self, body: dict[str, Any]) -> dict[str, Any]:
        access_key = str(body.get("access_key") or "").strip()
        secret_key = str(body.get("secret_key") or "").strip()
        endpoint_override = str(body.get("endpoint_url") or "").strip()
        if not access_key or not secret_key:
            raise ValueError("Both S3 Access Key and S3 Secret Key are required.")

        cfg = self._get_config()
        test_vol_cfg = VolumeS3Config(
            access_key=access_key,
            secret_key=secret_key,
            volume_id=cfg.volume.volume_id,
            volume_name=cfg.volume.volume_name,
            region=cfg.volume.region,
            endpoint_url=endpoint_override or cfg.volume.endpoint_url,
        )
        probe_storage = self._storage_probe_factory(test_vol_cfg)
        health = await probe_storage.health_check()
        if not health.get("ok"):
            raise RuntimeError(
                f"S3 credentials failed verification against {test_vol_cfg.endpoint_url}/{test_vol_cfg.volume_id}: "
                f"{health.get('error', 'unknown error')}"
            )

        env_updates = {
            "RUNPOD_S3_ACCESS_KEY": access_key,
            "RUNPOD_S3_SECRET_KEY": secret_key,
        }
        vol_updates: dict[str, Any] = {
            "access_key": access_key,
            "secret_key": secret_key,
        }
        if endpoint_override:
            env_updates["RUNPOD_S3_ENDPOINT_URL"] = endpoint_override
            vol_updates["endpoint_url"] = endpoint_override

        persist_env_updates(cfg.server.env_file_path, env_updates)
        await self._on_reconfigure({"volume": vol_updates})
        return await self.evaluate_status()

    async def apply_endpoint(self, body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "select").lower()
        control = self._get_control()
        cfg = self._get_config()

        if action == "create":
            name = str(body.get("name") or "comfyui-remote-worker").strip()
            image = str(body.get("image") or "").strip()
            gpu_pools = body.get("gpu_pools") or []
            if isinstance(gpu_pools, str):
                gpu_pools = [gpu_pools]
            gpu_pools = [str(p).strip() for p in gpu_pools if str(p).strip()]
            if not image:
                raise ValueError("Worker Docker image is required (e.g. youruser/comfyui-remote-worker:latest).")
            if not gpu_pools:
                raise ValueError("Select at least one GPU pool.")

            dcs = body.get("data_center_ids")
            if dcs is None and cfg.volume.region:
                dcs = [cfg.volume.region.upper()]

            exec_timeout = int(body.get("execution_timeout", int(cfg.runpod.job_timeout_seconds)))
            idle_timeout = int(body.get("idle_timeout", 120))
            if not (1 <= idle_timeout <= 3600):
                raise ValueError("idle_timeout must be between 1 and 3600 seconds.")
            if not (60 <= exec_timeout <= 7200):
                raise ValueError("execution_timeout must be between 60 and 7200 seconds.")

            # If using a public GHCR tag (e.g. `:latest`), pin the resolved digest on creation
            # so RunPod itself becomes the authoritative source of truth for future updates.
            deploy_image = image
            parsed_img = parse_ghcr_image(image)
            resolved_digest: str | None = parsed_img.pinned_digest if parsed_img else None
            if parsed_img is not None and not parsed_img.pinned_digest:
                live_digest = await self._image_checker.fetch_latest_digest(
                    parsed_img.repository, parsed_img.tag, force=True
                )
                if live_digest:
                    deploy_image = parsed_img.pinned_ref(live_digest)
                    resolved_digest = live_digest

            ep = await control.create_endpoint(
                name=name,
                image=deploy_image,
                gpu_pools=gpu_pools,
                network_volume_id=str(body.get("network_volume_id") or cfg.volume.volume_id or "") or None,
                data_center_ids=dcs,
                min_workers=int(body.get("min_workers", 0)),
                max_workers=int(body.get("max_workers", 1)),
                idle_timeout=idle_timeout,
                execution_timeout=exec_timeout,
                container_disk_gb=int(body.get("container_disk_gb", 20)),
                gpu_count=int(body.get("gpu_count", 1)),
                flashboot=str(body.get("flashboot") or "FLASHBOOT").strip() or "FLASHBOOT",
            )
            if parsed_img is not None and resolved_digest and ep.get("id"):
                self._record_endpoint_image_state(
                    endpoint_id=ep["id"],
                    image=deploy_image,
                    repository=parsed_img.repository,
                    tag=parsed_img.tag,
                    digest=resolved_digest,
                )
            env_updates = {
                "RUNPOD_ENDPOINT_ID": ep["id"],
                "RUNPOD_WORKER_IMAGE": image,
                "COMFY_REMOTE_JOB_TIMEOUT_SECONDS": str(exec_timeout),
            }
            rp_updates: dict[str, Any] = {
                "endpoint_id": ep["id"],
                "default_worker_image": image,
                "job_timeout_seconds": float(exec_timeout),
            }
        elif action == "select":
            ep_id = str(body.get("endpoint_id") or "").strip()
            if not ep_id:
                raise ValueError("endpoint_id is required.")
            ep = {"id": ep_id}
            env_updates = {"RUNPOD_ENDPOINT_ID": ep_id}
            rp_updates = {"endpoint_id": ep_id}
        else:
            raise ValueError(f"Unsupported endpoint action: {action!r}")

        persist_env_updates(cfg.server.env_file_path, env_updates)
        await self._on_reconfigure({"runpod": rp_updates})
        status = await self.evaluate_status()
        return {"endpoint": ep, **status}

    async def apply_endpoint_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        """Live-update Idle GPU Timer (`workers.idleTimeout`), Request Timeout (`timeout`),
        and/or Serverless GPU Pools (`gpu.pools`).
        """
        cfg = self._get_config()
        control = self._get_control()
        if not cfg.runpod.endpoint_id:
            raise ValueError("No RunPod Serverless endpoint is configured yet.")

        patch_payload: dict[str, Any] = {}
        env_updates: dict[str, str] = {}
        rp_updates: dict[str, Any] = {}

        if "idle_timeout" in body and body["idle_timeout"] is not None:
            idle_val = int(body["idle_timeout"])
            if not (1 <= idle_val <= 3600):
                raise ValueError("Idle GPU timer must be between 1 and 3600 seconds.")
            patch_payload["workers"] = {"idleTimeout": idle_val}

        if "execution_timeout" in body and body["execution_timeout"] is not None:
            exec_val = int(body["execution_timeout"])
            if not (60 <= exec_val <= 7200):
                raise ValueError("Request timeout must be between 60 and 7200 seconds.")
            # RunPod API v2 expects `timeout` in milliseconds
            patch_payload["timeout"] = exec_val * 1000
            env_updates["COMFY_REMOTE_JOB_TIMEOUT_SECONDS"] = str(exec_val)
            rp_updates["job_timeout_seconds"] = float(exec_val)

        if "gpu_pools" in body and body["gpu_pools"] is not None:
            raw_pools = body["gpu_pools"]
            if isinstance(raw_pools, str):
                raw_pools = [raw_pools]
            if not isinstance(raw_pools, list):
                raise ValueError("gpu_pools must be a list of RunPod GPU pool IDs.")
            clean_pools = list(dict.fromkeys(str(p).strip() for p in raw_pools if str(p).strip()))
            if not clean_pools:
                raise ValueError("Select at least one GPU pool.")
            gpu_count = int(body.get("gpu_count") or 1)
            patch_payload["gpu"] = {"pools": clean_pools, "count": max(1, gpu_count)}

        if not patch_payload:
            raise ValueError(
                "Provide at least one setting to update (idle_timeout, execution_timeout, or gpu_pools)."
            )

        updated_ep = await control.update_endpoint(cfg.runpod.endpoint_id, patch_payload)
        if env_updates:
            persist_env_updates(cfg.server.env_file_path, env_updates)
        if rp_updates:
            await self._on_reconfigure({"runpod": rp_updates})

        status = await self.evaluate_status()
        return {"updated_endpoint": updated_ep, **status}

    async def get_introspect_progress(self) -> dict[str, Any]:
        """Return live Step 5 progress enriched with real-time RunPod worker states."""
        state = dict(self._introspect_progress)
        started_at = state.get("started_at")
        if state.get("active") and isinstance(started_at, (int, float)):
            state["elapsed_seconds"] = round(max(0.0, time.monotonic() - started_at), 1)

        cfg = self._get_config()
        if (
            state.get("active")
            and state.get("action") == "introspect"
            and state.get("phase") in ("submitting", "queued", "initializing", "running")
            and cfg.runpod.api_key
            and cfg.runpod.endpoint_id
        ):
            try:
                worker_info = await self._get_control().list_workers(cfg.runpod.endpoint_id)
                summary = worker_info.get("summary") or {}
                workers = worker_info.get("workers") or []
                state["workers"] = summary
                gpu_names = sorted({w["gpu_type"] for w in workers if w.get("gpu_type")})
                gpu_suffix = f" on {', '.join(gpu_names)}" if gpu_names else ""

                if state.get("job_status") == "IN_PROGRESS" or summary.get("running", 0) > 0:
                    state["phase"] = "running"
                    state["percent"] = max(int(state.get("percent", 0)), 72)
                    state["message"] = f"Worker running{gpu_suffix} — starting ComfyUI & snapshotting nodes…"
                    state["detail"] = "Usually takes 10–25 seconds once the container starts."
                elif summary.get("initializing", 0) > 0:
                    state["phase"] = "initializing"
                    elapsed = float(state.get("elapsed_seconds", 0.0))
                    # Smoothly advance from 20% -> 65% during a typical 2-6 min first pull
                    est = min(65, 20 + int((elapsed / 360.0) * 45))
                    state["percent"] = max(int(state.get("percent", 0)), est)
                    state["message"] = f"Cold-starting Serverless worker{gpu_suffix} (pulling/unpacking container image)…"
                    state["detail"] = (
                        "First-ever pull of an uncached image typically takes ~2–6 min (we wait up to 10 min); "
                        "later FlashBoot starts take ~10–30s."
                    )
                elif summary.get("idle", 0) > 0:
                    state["phase"] = "queued"
                    state["percent"] = max(int(state.get("percent", 0)), 55)
                    state["message"] = f"Worker ready{gpu_suffix} — dispatching introspection job…"
                    state["detail"] = "Container image is loaded and ready to execute."
                elif summary.get("throttled", 0) > 0:
                    state["phase"] = "queued"
                    state["percent"] = max(int(state.get("percent", 0)), 20)
                    dc = cfg.volume.region.upper() if cfg.volume.region else "your datacenter"
                    state["message"] = f"Waiting for an available GPU slot in {dc} (worker throttled)…"
                    state["detail"] = "RunPod will assign a GPU as soon as capacity frees up in your selected pool."

                if (
                    summary.get("unhealthy", 0) > 0
                    and summary.get("running", 0) == 0
                    and summary.get("idle", 0) == 0
                ):
                    state["warning"] = (
                        f"{summary['unhealthy']} worker(s) became UNHEALTHY during startup. "
                        "If this persists, check your worker image logs in RunPod Console or purge the queue."
                    )
            except Exception as exc:
                logger.debug("Worker progress poll skipped: %s", exc)

        # Strip monotonic timestamp before serializing to client
        state.pop("started_at", None)
        return state

    async def apply_introspect(self, body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "sync").lower()
        metadata = self._get_metadata()
        started_at = time.monotonic()

        self._introspect_progress = {
            "active": True,
            "action": action,
            "phase": "submitting" if action == "introspect" else "syncing",
            "percent": 10 if action == "introspect" else 35,
            "message": (
                "Submitting introspection job to RunPod Serverless…"
                if action == "introspect"
                else "Syncing node metadata & models from Network Volume via S3…"
            ),
            "detail": (
                "Waking 1 Serverless worker to snapshot /object_info and extensions."
                if action == "introspect"
                else "Zero GPU cost — reading directly from your volume."
            ),
            "warning": None,
            "job_id": None,
            "job_status": None,
            "started_at": started_at,
            "elapsed_seconds": 0.0,
            "workers": None,
        }

        def _on_progress(evt: dict[str, Any]) -> None:
            phase = str(evt.get("phase") or "queued")
            job_status = evt.get("job_status")
            job_id = evt.get("job_id")
            elapsed = float(evt.get("elapsed_seconds") or 0.0)
            self._introspect_progress["phase"] = phase
            self._introspect_progress["elapsed_seconds"] = elapsed
            if job_id:
                self._introspect_progress["job_id"] = job_id
            if job_status:
                self._introspect_progress["job_status"] = job_status
            if phase == "queued":
                self._introspect_progress["percent"] = max(self._introspect_progress["percent"], 20)
                self._introspect_progress["message"] = "Job queued on RunPod — provisioning Serverless GPU worker…"
                self._introspect_progress["detail"] = (
                    "First cold start pulls the worker image (~2–6 min; we wait up to 10 min); "
                    "warm/FlashBoot starts take ~10–30s."
                )
            elif phase == "running":
                self._introspect_progress["percent"] = max(self._introspect_progress["percent"], 72)
                self._introspect_progress["message"] = "Worker running — starting ComfyUI & snapshotting node schemas…"
                self._introspect_progress["detail"] = "Usually takes 10–25 seconds once the container starts."
            elif phase == "syncing":
                self._introspect_progress["percent"] = 90
                self._introspect_progress["message"] = "Downloading _meta/ bundle from Network Volume via S3…"
                self._introspect_progress["detail"] = "Almost done — loading node definitions into your local UI."
            elif phase == "completed":
                self._introspect_progress["percent"] = 100
                self._introspect_progress["message"] = "Introspection & sync complete!"
                self._introspect_progress["detail"] = ""

        try:
            if action == "introspect":
                timeout = float(body.get("timeout", 600.0))
                result = await metadata.trigger_remote_introspect(
                    timeout_seconds=timeout,
                    on_progress=_on_progress,
                )
            elif action == "sync":
                result = await metadata.sync_from_volume(force=True)
            else:
                raise ValueError(f"Unsupported metadata action: {action!r}")

            if self._on_soft_reboot is not None:
                await self._on_soft_reboot()

            self._introspect_progress.update(
                {
                    "active": False,
                    "phase": "completed",
                    "percent": 100,
                    "message": "Node schema & metadata sync complete.",
                    "detail": "",
                    "elapsed_seconds": round(time.monotonic() - started_at, 1),
                }
            )
            status = await self.evaluate_status()
            return {"sync_result": result, **status}
        except Exception as exc:
            self._introspect_progress.update(
                {
                    "active": False,
                    "phase": "error",
                    "message": str(exc),
                    "elapsed_seconds": round(time.monotonic() - started_at, 1),
                }
            )
            raise

    async def reset_deployment(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """Selectively clear only stale deployment bindings and `_meta/` cache.

        Always preserves account secrets (`RUNPOD_API_KEY`, S3 keys), pre-fill hints
        (`RUNPOD_VOLUME_NAME`, `RUNPOD_VOLUME_REGION`, `RUNPOD_WORKER_IMAGE`),
        and local user data (`user/`, `state.db`, `input/`, `output/`).
        """
        cfg = self._get_config()
        payload = body or {}
        has_explicit = any(
            k in payload for k in ("clear_volume", "clear_endpoint", "clear_meta_cache")
        )
        if has_explicit:
            clear_volume = bool(payload.get("clear_volume"))
            clear_endpoint = bool(payload.get("clear_endpoint"))
            clear_meta_cache = bool(payload.get("clear_meta_cache"))
        else:
            status_now = await self.evaluate_status()
            flags = (status_now.get("drift") or {}).get("flags") or {}
            clear_volume = bool(flags.get("clear_volume"))
            clear_endpoint = bool(flags.get("clear_endpoint"))
            clear_meta_cache = bool(flags.get("clear_meta_cache"))

        keys_to_remove: list[str] = []
        reconf_updates: dict[str, Any] = {}
        if clear_volume:
            keys_to_remove.append("RUNPOD_VOLUME_ID")
            reconf_updates.setdefault("volume", {})["volume_id"] = ""
        if clear_endpoint:
            keys_to_remove.append("RUNPOD_ENDPOINT_ID")
            reconf_updates.setdefault("runpod", {})["endpoint_id"] = ""

        if keys_to_remove:
            remove_env_keys(cfg.server.env_file_path, keys_to_remove)
        if clear_meta_cache:
            self._get_metadata().clear_deployment_cache()
        if reconf_updates:
            await self._on_reconfigure(reconf_updates)
        if clear_meta_cache and self._on_soft_reboot is not None:
            await self._on_soft_reboot()

        status = await self.evaluate_status()
        return {
            "cleared": {
                "volume_id": clear_volume,
                "endpoint_id": clear_endpoint,
                "meta_cache": clear_meta_cache,
            },
            **status,
        }

    async def roll_endpoint_image(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """Trigger a RunPod Serverless rolling update pinned to the latest GHCR image digest."""
        cfg = self._get_config()
        control = self._get_control()
        if not cfg.runpod.endpoint_id:
            raise ValueError("No RunPod Serverless endpoint is configured yet.")

        ep_match: dict[str, Any] | None = None
        for ep in await control.list_endpoints():
            if ep["id"] == cfg.runpod.endpoint_id:
                ep_match = ep
                break
        if ep_match is None:
            raise ValueError(f"Endpoint '{cfg.runpod.endpoint_id}' was not found on your RunPod account.")

        saved = self._read_endpoint_image_state(cfg.runpod.endpoint_id) or {}
        payload = body or {}
        raw_image = str(
            payload.get("image") or ep_match.get("image") or cfg.runpod.default_worker_image or ""
        ).strip()
        parsed = parse_ghcr_image(raw_image)
        if parsed is None:
            raise ValueError(
                f"Automatic rolling update currently supports public ghcr.io images (got '{raw_image}')."
            )

        from_digest = parsed.pinned_digest or (
            str(saved.get("digest")).strip().lower() if saved.get("digest") else None
        )
        target_tag = str(payload.get("tag") or saved.get("tag") or parsed.tag or "latest").strip()
        latest_digest = await self._image_checker.fetch_latest_digest(
            parsed.repository, target_tag, force=True
        )
        if not latest_digest:
            raise RuntimeError(
                f"Could not fetch latest manifest digest for '{parsed.base_ref}:{target_tag}' from GHCR."
            )

        pinned_image = parsed.pinned_ref(latest_digest)
        await control.update_endpoint(cfg.runpod.endpoint_id, {"image": pinned_image})
        self._record_endpoint_image_state(
            endpoint_id=cfg.runpod.endpoint_id,
            image=pinned_image,
            repository=parsed.repository,
            tag=target_tag,
            digest=latest_digest,
        )
        rollout_op: dict[str, Any] | None = None
        if self._ops is not None:
            rollout_op = self._ops.create_op(
                "image_rollout",
                endpoint_id=cfg.runpod.endpoint_id,
                repository=parsed.base_ref,
                tag=target_tag,
                from_digest=from_digest,
                from_short=short_digest(from_digest),
                target_digest=latest_digest,
                target_short=short_digest(latest_digest),
                target_image=pinned_image,
                status="rolling",
                phase="rolling",
                message=f"Rolling update triggered to {short_digest(latest_digest)}. Checking worker states…",
                workers=None,
                pre_rollout_running=0,
                post_rollout_ready=0,
            )
        status = await self.evaluate_status(force_image_check=False)
        return {
            "updated": True,
            "endpoint_id": cfg.runpod.endpoint_id,
            "image": pinned_image,
            "digest": latest_digest,
            "short_digest": short_digest(latest_digest),
            "rollout": rollout_op,
            **status,
        }

    @staticmethod
    def _parse_iso_ts(value: Any) -> float | None:
        if not value:
            return None
        try:
            text = str(value).strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            return None

    async def get_rollout_status(self, op_id: str | None = None) -> dict[str, Any]:
        """Evaluate live RunPod worker drain/init state against a persisted `image_rollout` op."""
        if self._ops is None:
            return {"rollout": None}

        cfg = self._get_config()
        rollout = (
            self._ops.get_op(op_id)
            if op_id
            else self._ops.get_active_rollout(cfg.runpod.endpoint_id)
            or self._ops.get_latest_rollout(cfg.runpod.endpoint_id)
        )
        if rollout is None:
            return {"rollout": None}

        rollout_id = str(rollout["op_id"])
        started_at = float(rollout.get("started_at") or time.time())
        endpoint_id = str(rollout.get("endpoint_id") or cfg.runpod.endpoint_id or "")

        if rollout.get("status") != "rolling" or not endpoint_id or not cfg.runpod.api_key:
            end_t = float(rollout.get("finished_at") or time.time())
            rollout["elapsed_seconds"] = round(max(0.0, end_t - started_at), 1)
            return {"rollout": rollout}

        try:
            worker_info = await self._get_control().list_workers(endpoint_id)
            summary = worker_info.get("summary") or {}
            workers = worker_info.get("workers") or []

            pre_running = 0
            post_ready = 0
            initializing = int(summary.get("initializing", 0))
            throttled = int(summary.get("throttled", 0))
            unhealthy = int(summary.get("unhealthy", 0))

            for w in workers:
                w_status = str(w.get("status") or "").upper()
                w_ts = self._parse_iso_ts(w.get("started_at"))
                is_pre = w_ts is not None and w_ts < started_at
                if w_status == "RUNNING" and is_pre:
                    pre_running += 1
                elif w_status in ("IDLE", "RUNNING") and not is_pre:
                    post_ready += 1

            elapsed = round(max(0.0, time.time() - started_at), 1)
            if pre_running > 0:
                new_status = "rolling"
                phase = "draining_old_workers"
                message = (
                    f"Draining {pre_running} previous worker(s) before switching to "
                    f"{rollout.get('target_short') or 'new digest'}…"
                )
            elif initializing > 0:
                new_status = "rolling"
                phase = "pulling_image"
                message = (
                    f"Pulling/starting new worker image {rollout.get('target_short') or ''}…"
                )
            elif throttled > 0:
                new_status = "rolling"
                phase = "waiting_for_gpu"
                message = "Waiting for an available GPU slot to start the new worker image…"
            elif unhealthy > 0 and post_ready == 0:
                new_status = "failed"
                phase = "unhealthy"
                message = f"{unhealthy} worker(s) reported UNHEALTHY during rollout. Check RunPod logs."
            else:
                # No pre-rollout workers draining, none initializing/throttled -> endpoint is cleanly pinned & ready!
                new_status = "settled"
                phase = "settled"
                message = (
                    f"Rolling update settled on {rollout.get('target_short') or 'new digest'}."
                    + (
                        " (Min=0 endpoint — next job will cold-start on the new image.)"
                        if post_ready == 0
                        else f" ({post_ready} worker(s) ready on the new image.)"
                    )
                )

            updates: dict[str, Any] = {
                "status": new_status,
                "phase": phase,
                "message": message,
                "workers": summary,
                "pre_rollout_running": pre_running,
                "post_rollout_ready": post_ready,
            }
            if new_status in ("settled", "failed"):
                updates["finished_at"] = time.time()
            rollout = self._ops.update_op(rollout_id, **updates) or rollout
            rollout["elapsed_seconds"] = elapsed
        except Exception as exc:
            logger.debug("Rollout status poll skipped: %s", exc)
            rollout["elapsed_seconds"] = round(max(0.0, time.time() - started_at), 1)

        return {"rollout": rollout}

    # --- Route registration ---

    def add_routes(self, routes: web.RouteTableDef) -> None:
        @routes.get("/remote/setup/status")
        async def setup_status(request: web.Request) -> web.Response:
            force_img = request.rel_url.query.get("check_image", "").lower() in ("1", "true", "yes")
            return web.json_response(await self.evaluate_status(force_image_check=force_img))

        @routes.get("/remote/setup/endpoint/rollout-status")
        async def endpoint_rollout_status(request: web.Request) -> web.Response:
            op_id = request.rel_url.query.get("op_id") or None
            return web.json_response(await self.get_rollout_status(op_id=op_id))

        @routes.post("/remote/setup/endpoint/update-image")
        async def update_endpoint_image(request: web.Request) -> web.Response:
            try:
                body = await request.json()
            except Exception:
                body = {}
            try:
                res = await self.roll_endpoint_image(body if isinstance(body, dict) else {})
                return web.json_response(res)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except RuntimeError as exc:
                return web.json_response({"error": str(exc)}, status=502)
            except RunPodError as exc:
                return web.json_response({"error": str(exc)}, status=502)

        @routes.post("/remote/setup/reset-deployment")
        async def reset_deployment(request: web.Request) -> web.Response:
            try:
                body = await request.json()
            except Exception:
                body = {}
            try:
                res = await self.reset_deployment(body if isinstance(body, dict) else {})
                return web.json_response(res)
            except Exception as exc:
                return web.json_response({"error": str(exc)}, status=500)

        @routes.get("/remote/setup/options/volumes")
        async def volume_options(request: web.Request) -> web.Response:
            try:
                return web.json_response(await self.get_volume_options())
            except RunPodError as exc:
                return web.json_response({"error": str(exc)}, status=502)

        @routes.get("/remote/setup/options/endpoints")
        async def endpoint_options(request: web.Request) -> web.Response:
            try:
                return web.json_response(await self.get_endpoint_options())
            except RunPodError as exc:
                return web.json_response({"error": str(exc)}, status=502)

        @routes.post("/remote/setup/step/api_key")
        async def step_api_key(request: web.Request) -> web.Response:
            try:
                body = await request.json()
                res = await self.apply_api_key(str(body.get("api_key") or ""))
                return web.json_response(res)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except RunPodError as exc:
                return web.json_response({"error": str(exc)}, status=401)

        @routes.post("/remote/setup/step/volume")
        async def step_volume(request: web.Request) -> web.Response:
            try:
                body = await request.json()
                res = await self.apply_volume(body)
                return web.json_response(res)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except RunPodError as exc:
                return web.json_response({"error": str(exc)}, status=502)

        @routes.post("/remote/setup/step/s3_keys")
        async def step_s3_keys(request: web.Request) -> web.Response:
            try:
                body = await request.json()
                res = await self.apply_s3_keys(body)
                return web.json_response(res)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except RuntimeError as exc:
                return web.json_response({"error": str(exc)}, status=400)

        @routes.post("/remote/setup/step/endpoint")
        async def step_endpoint(request: web.Request) -> web.Response:
            try:
                body = await request.json()
                res = await self.apply_endpoint(body)
                return web.json_response(res)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except RunPodError as exc:
                return web.json_response({"error": str(exc)}, status=502)

        @routes.patch("/remote/setup/endpoint/settings")
        @routes.post("/remote/setup/endpoint/settings")
        async def endpoint_settings(request: web.Request) -> web.Response:
            try:
                body = await request.json()
                res = await self.apply_endpoint_settings(body if isinstance(body, dict) else {})
                return web.json_response(res)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except RunPodError as exc:
                return web.json_response({"error": str(exc)}, status=502)

        @routes.get("/remote/setup/step/introspect/progress")
        async def step_introspect_progress(request: web.Request) -> web.Response:
            return web.json_response(await self.get_introspect_progress())

        @routes.post("/remote/setup/step/introspect/purge")
        async def step_introspect_purge(request: web.Request) -> web.Response:
            try:
                res = await self._get_runpod().purge_queue()
                return web.json_response({"purged": True, "result": res})
            except Exception as exc:
                return web.json_response({"error": str(exc)}, status=502)

        @routes.post("/remote/setup/step/introspect")
        async def step_introspect(request: web.Request) -> web.Response:
            try:
                body = await request.json()
            except Exception:
                body = {}
            try:
                res = await self.apply_introspect(body if isinstance(body, dict) else {})
                return web.json_response(res)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except Exception as exc:
                payload: dict[str, Any] = {"error": str(exc)}
                err_kind = getattr(exc, "error_kind", None)
                err_details = getattr(exc, "error_details", None)
                if err_kind:
                    payload["error_kind"] = err_kind
                if err_details:
                    payload["error_details"] = err_details
                return web.json_response(payload, status=502)
