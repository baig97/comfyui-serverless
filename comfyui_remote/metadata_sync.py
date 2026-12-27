"""Metadata & model-list synchronization between RunPod Network Volume and local UI.

Responsibilities:
- Sync `_meta/` bundle (`object_info.json`, `embeddings.json`, `extensions.json`,
  `extensions.tar.gz`, `i18n.json`, `workflow_templates.json`, `node_replacements.json`,
  `global_subgraphs.json`, `system_stats.json`, `manifest.json`) from the Network
  Volume via S3 API (zero GPU cost).
- List models from `<models_prefix>/*` via S3 API with TTL caching and map them into
  all standard ComfyUI model categories (`checkpoints`, `loras`, `vae`, etc.).
- Live-patch `/api/object_info` combo dropdowns (both V1 and V3 node schemas) with the
  current Network Volume model inventory and available input files so adding a model to
  the volume appears immediately without needing a GPU introspection run.
- Trigger a RunPod `introspect` job on demand when custom nodes are added/updated.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import mimetypes
import os
import shutil
import tarfile
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Callable

from comfyui_remote.config import (
    DEFAULT_MODEL_FOLDERS,
    RemoteConfig,
    map_legacy_folder,
)
from comfyui_remote.runpod_client import RunPodClient
from comfyui_remote.storage import StorageBackend, StorageObjectNotFoundError

logger = logging.getLogger(__name__)

# Core & official ComfyUI node parameters whose dropdown choices come from model or input folders,
# aligned with `comfyui-frontend-package`'s `assetsStore` mapping table.
# Users can extend this via `server.model_input_overrides` in config.
CORE_NODE_FOLDER_MAPPINGS: dict[tuple[str, str], str] = {
    ("CheckpointLoaderSimple", "ckpt_name"): "checkpoints",
    ("CheckpointLoader", "ckpt_name"): "checkpoints",
    ("CheckpointLoader", "config_name"): "configs",
    ("ImageOnlyCheckpointLoader", "ckpt_name"): "checkpoints",
    ("unCLIPCheckpointLoader", "ckpt_name"): "checkpoints",
    ("DynamiCrafterModelLoader", "ckpt_name"): "checkpoints",
    ("LoraLoader", "lora_name"): "loras",
    ("LoraLoaderModelOnly", "lora_name"): "loras",
    ("WanVideoLoraSelect", "lora"): "loras",
    ("LTXICLoRALoaderModelOnly", "lora_name"): "loras",
    ("VAELoader", "vae_name"): "vae",
    ("ControlNetLoader", "control_net_name"): "controlnet",
    ("DiffControlNetLoader", "control_net_name"): "controlnet",
    ("DynamiCrafterCNLoader", "ckpt_name"): "controlnet",
    ("UNETLoader", "unet_name"): "diffusion_models",
    ("MelBandRoFormerModelLoader", "model_name"): "diffusion_models",
    ("CLIPLoader", "clip_name"): "text_encoders",
    ("DualCLIPLoader", "clip_name1"): "text_encoders",
    ("DualCLIPLoader", "clip_name2"): "text_encoders",
    ("TripleCLIPLoader", "clip_name1"): "text_encoders",
    ("TripleCLIPLoader", "clip_name2"): "text_encoders",
    ("TripleCLIPLoader", "clip_name3"): "text_encoders",
    ("QuadrupleCLIPLoader", "clip_name1"): "text_encoders",
    ("QuadrupleCLIPLoader", "clip_name2"): "text_encoders",
    ("QuadrupleCLIPLoader", "clip_name3"): "text_encoders",
    ("QuadrupleCLIPLoader", "clip_name4"): "text_encoders",
    ("CLIPVisionLoader", "clip_name"): "clip_vision",
    ("StyleModelLoader", "style_model_name"): "style_models",
    ("GLIGENLoader", "gligen_name"): "gligen",
    ("UpscaleModelLoader", "model_name"): "upscale_models",
    ("LatentUpscaleModelLoader", "model_name"): "latent_upscale_models",
    ("HypernetworkLoader", "hypernetwork_name"): "hypernetworks",
    ("PhotoMakerLoader", "photomaker_model_name"): "photomaker",
    ("DiffusersLoader", "model_path"): "diffusers",
    ("AudioEncoderLoader", "audio_encoder_name"): "audio_encoders",
    ("ModelPatchLoader", "name"): "model_patches",
    ("LoadBackgroundRemovalModel", "bg_removal_name"): "background_removal",
    ("LoadMoGeModel", "model_name"): "geometry_estimation",
    ("FrameInterpolationModelLoader", "model_name"): "frame_interpolation",
    ("OpticalFlowLoader", "model_name"): "optical_flow",
    ("OnnxDetectionModelLoader", "yolo_model"): "detection",
    ("ADE_LoadAnimateDiffModel", "model_name"): "animatediff_models",
    ("ADE_AnimateDiffLoRALoader", "name"): "animatediff_motion_lora",
    ("SAMLoader", "model_name"): "sams",
    ("DownloadAndLoadSAM2Model", "model"): "sam2",
    ("DownloadAndLoadDepthAnythingV3Model", "model"): "depthanything3",
    ("IPAdapterModelLoader", "ipadapter_file"): "ipadapter",
    ("LoadNLFModel", "nlf_model"): "nlf",
    ("SeedVR2LoadDiTModel", "model"): "SEEDVR2",
    ("UltraShapeLoadModel", "checkpoint"): "UltraShape",
    ("INPAINT_LoadInpaintModel", "model_name"): "inpaint",
    ("INPAINT_LoadFooocusInpaint", "head"): "inpaint",
    ("INPAINT_LoadFooocusInpaint", "patch"): "inpaint",
    ("RIFE VFI", "ckpt_name"): "rife",
    ("FILM VFI", "ckpt_name"): "film",
    ("ATM VFI", "ckpt_name"): "atm",
    ("MOMO VFI", "ckpt_name"): "momo",
    ("LayerMask: ObjectDetectorYOLO8", "yolo_model"): "yolo",
    ("LoadImage", "image"): "__input_images__",
    ("LoadImageMask", "image"): "__input_images__",
}

# Minimal fallback node schema so the frontend renders cleanly even before the
# first RunPod introspection run.
FALLBACK_OBJECT_INFO: dict[str, Any] = {
    "CheckpointLoaderSimple": {
        "input": {"required": {"ckpt_name": [[], {"tooltip": "The name of the checkpoint (model) to load."}]}},
        "input_order": {"required": ["ckpt_name"]},
        "is_input_list": False,
        "output": ["MODEL", "CLIP", "VAE"],
        "output_is_list": [False, False, False],
        "output_name": ["MODEL", "CLIP", "VAE"],
        "name": "CheckpointLoaderSimple",
        "display_name": "Load Checkpoint",
        "description": "Loads a diffusion model checkpoint.",
        "python_module": "nodes",
        "category": "loaders",
        "output_node": False,
    },
    "CLIPTextEncode": {
        "input": {
            "required": {
                "text": ["STRING", {"multiline": True, "dynamicPrompts": True}],
                "clip": ["CLIP", {}],
            }
        },
        "input_order": {"required": ["text", "clip"]},
        "is_input_list": False,
        "output": ["CONDITIONING"],
        "output_is_list": [False],
        "output_name": ["CONDITIONING"],
        "name": "CLIPTextEncode",
        "display_name": "CLIP Text Encode (Prompt)",
        "description": "Encodes a text prompt using a CLIP model.",
        "python_module": "nodes",
        "category": "conditioning",
        "output_node": False,
    },
    "EmptyLatentImage": {
        "input": {
            "required": {
                "width": ["INT", {"default": 512, "min": 16, "max": 16384, "step": 8}],
                "height": ["INT", {"default": 512, "min": 16, "max": 16384, "step": 8}],
                "batch_size": ["INT", {"default": 1, "min": 1, "max": 4096}],
            }
        },
        "input_order": {"required": ["width", "height", "batch_size"]},
        "is_input_list": False,
        "output": ["LATENT"],
        "output_is_list": [False],
        "output_name": ["LATENT"],
        "name": "EmptyLatentImage",
        "display_name": "Empty Latent Image",
        "description": "Create a new batch of empty latent images.",
        "python_module": "nodes",
        "category": "latent",
        "output_node": False,
    },
    "KSampler": {
        "input": {
            "required": {
                "model": ["MODEL", {}],
                "seed": ["INT", {"default": 0, "min": 0, "max": 0xFFFFFFFFFFFFFFFF}],
                "steps": ["INT", {"default": 20, "min": 1, "max": 10000}],
                "cfg": ["FLOAT", {"default": 8.0, "min": 0.0, "max": 100.0, "step": 0.1}],
                "sampler_name": [["euler", "euler_ancestral", "dpmpp_2m", "dpmpp_sde", "ddim"], {}],
                "scheduler": [["normal", "karras", "exponential", "sgm_uniform", "simple"], {}],
                "positive": ["CONDITIONING", {}],
                "negative": ["CONDITIONING", {}],
                "latent_image": ["LATENT", {}],
                "denoise": ["FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0, "step": 0.01}],
            }
        },
        "input_order": {
            "required": [
                "model",
                "seed",
                "steps",
                "cfg",
                "sampler_name",
                "scheduler",
                "positive",
                "negative",
                "latent_image",
                "denoise",
            ]
        },
        "is_input_list": False,
        "output": ["LATENT"],
        "output_is_list": [False],
        "output_name": ["LATENT"],
        "name": "KSampler",
        "display_name": "KSampler",
        "description": "Denoises latent images using a diffusion model.",
        "python_module": "nodes",
        "category": "sampling",
        "output_node": False,
    },
    "VAEDecode": {
        "input": {"required": {"samples": ["LATENT", {}], "vae": ["VAE", {}]}},
        "input_order": {"required": ["samples", "vae"]},
        "is_input_list": False,
        "output": ["IMAGE"],
        "output_is_list": [False],
        "output_name": ["IMAGE"],
        "name": "VAEDecode",
        "display_name": "VAE Decode",
        "description": "Decodes latent images back into pixel space.",
        "python_module": "nodes",
        "category": "latent",
        "output_node": False,
    },
    "SaveImage": {
        "input": {
            "required": {
                "images": ["IMAGE", {}],
                "filename_prefix": ["STRING", {"default": "ComfyUI"}],
            }
        },
        "input_order": {"required": ["images", "filename_prefix"]},
        "is_input_list": False,
        "output": [],
        "output_is_list": [],
        "output_name": [],
        "name": "SaveImage",
        "display_name": "Save Image",
        "description": "Saves the input images to the output directory.",
        "python_module": "nodes",
        "category": "image",
        "output_node": True,
    },
    "LoadImage": {
        "input": {"required": {"image": [[], {"image_upload": True}]}},
        "input_order": {"required": ["image"]},
        "is_input_list": False,
        "output": ["IMAGE", "MASK"],
        "output_is_list": [False, False],
        "output_name": ["IMAGE", "MASK"],
        "name": "LoadImage",
        "display_name": "Load Image",
        "description": "Loads an image from the input directory.",
        "python_module": "nodes",
        "category": "image",
        "output_node": False,
    },
}


def _patch_input_spec(spec: Any, choices: list[str]) -> Any:
    """Update a V1 or V3 combo input definition in-place with fresh choices."""
    if not isinstance(spec, list) or not spec:
        return spec
    first = spec[0]
    # V1 format: [[option1, option2, ...], {extra}]
    if isinstance(first, list):
        updated = list(spec)
        updated[0] = list(choices)
        return updated
    # V3 format: ["COMBO", {"options": [...], ...}]
    if first == "COMBO" and len(spec) >= 2 and isinstance(spec[1], dict):
        updated = list(spec)
        opts = dict(spec[1])
        opts["options"] = list(choices)
        updated[1] = opts
        return updated
    return spec


def _is_image_filename(name: str) -> bool:
    ext = os.path.splitext(name)[1].lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tiff", ".tif"):
        return True
    mime, _ = mimetypes.guess_type(name)
    return bool(mime and mime.startswith("image/"))


class MetadataSyncService:
    """Manages local metadata cache and live S3 model discovery."""

    SOURCE_BINDING_FILE = "source_binding.json"

    META_JSON_FILES = (
        "manifest",
        "object_info",
        "embeddings",
        "extensions",
        "i18n",
        "workflow_templates",
        "node_replacements",
        "global_subgraphs",
        "system_stats",
        "models",
        "installed_nodes",
        "import_fail_info",
        "nodes_revision",
    )

    def __init__(
        self,
        config: RemoteConfig,
        storage: StorageBackend,
        runpod_client: RunPodClient | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.runpod_client = runpod_client
        self.meta_dir = config.server.meta_dir
        self.extensions_dir = self.meta_dir / "extensions_bundle"
        self.meta_dir.mkdir(parents=True, exist_ok=True)

        self._meta_cache: dict[str, Any] = {}
        self._source_binding: dict[str, Any] | None = None
        self._model_files: dict[str, list[dict[str, Any]]] = {}
        self._model_cache_ts: float = 0.0
        self._input_files: list[str] = []
        self._input_cache_ts: float = 0.0
        self._lock = asyncio.Lock()

        # Build effective node->folder mapping including user overrides
        self._node_folder_map: dict[tuple[str, str], str] = dict(CORE_NODE_FOLDER_MAPPINGS)
        for key_str, folder_name in config.server.model_input_overrides.items():
            if "." in key_str:
                cls_name, param = key_str.split(".", 1)
                self._node_folder_map[(cls_name.strip(), param.strip())] = map_legacy_folder(
                    folder_name.strip()
                )

        self._load_local_meta_disk()

    def _load_local_meta_disk(self) -> None:
        for name in self.META_JSON_FILES:
            path = self.meta_dir / f"{name}.json"
            if path.is_file():
                try:
                    self._meta_cache[name] = json.loads(path.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.warning("Failed reading cached %s: %s", path, exc)
        binding_path = self.meta_dir / self.SOURCE_BINDING_FILE
        if binding_path.is_file():
            try:
                loaded = json.loads(binding_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._source_binding = loaded
            except Exception as exc:
                logger.warning("Failed reading %s: %s", binding_path, exc)

    def get_source_binding(self) -> dict[str, Any] | None:
        return dict(self._source_binding) if isinstance(self._source_binding, dict) else None

    def _record_source_binding(self) -> None:
        binding = {
            "volume_id": (self.config.volume.volume_id or "").strip(),
            "endpoint_id": (self.config.runpod.endpoint_id or "").strip(),
            "synced_at": int(time.time()),
        }
        self._source_binding = binding
        try:
            (self.meta_dir / self.SOURCE_BINDING_FILE).write_text(
                json.dumps(binding, indent=2), encoding="utf-8"
            )
        except OSError as exc:
            logger.warning("Failed writing %s: %s", self.SOURCE_BINDING_FILE, exc)

    def has_cached_deployment_meta(self) -> bool:
        """True if local deployment-specific metadata files exist in memory or on disk."""
        if self._meta_cache:
            return True
        if any((self.meta_dir / f"{name}.json").is_file() for name in self.META_JSON_FILES):
            return True
        return self.extensions_dir.is_dir() and any(self.extensions_dir.iterdir())

    def clear_deployment_cache(self) -> None:
        """Clear deployment-bound `_meta/` files, extensions bundle, and in-memory caches.

        Preserves local user data (`user/`, `state.db`, `input/`, `output/`) and credentials.
        """
        self._meta_cache.clear()
        self._source_binding = None
        self._model_files.clear()
        self._model_cache_ts = 0.0
        self._input_files.clear()
        self._input_cache_ts = 0.0

        for name in (*self.META_JSON_FILES, "source_binding"):
            path = self.meta_dir / f"{name}.json"
            if path.is_file():
                try:
                    path.unlink()
                except OSError as exc:
                    logger.warning("Failed deleting cached %s: %s", path, exc)

        if self.extensions_dir.is_dir():
            try:
                shutil.rmtree(self.extensions_dir)
            except OSError as exc:
                logger.warning("Failed deleting cached %s: %s", self.extensions_dir, exc)

    def has_remote_snapshot(self, expected_volume_id: str | None = None) -> bool:
        if not ("object_info" in self._meta_cache and bool(self._meta_cache["object_info"])):
            return False
        if expected_volume_id:
            binding = self._source_binding or {}
            bound_vol = str(binding.get("volume_id") or "").strip()
            if bound_vol and bound_vol != expected_volume_id.strip():
                return False
        return True

    def get_manifest(self) -> dict[str, Any] | None:
        return self._meta_cache.get("manifest")

    async def sync_from_volume(self, force: bool = True) -> dict[str, Any]:
        """Download `_meta/*` bundle and refresh live model/input lists from storage."""
        async with self._lock:
            synced_files: list[str] = []
            meta_prefix = self.config.volume.meta_prefix

            if self.storage.configured:
                for name in self.META_JSON_FILES:
                    key = f"{meta_prefix}/{name}.json" if meta_prefix else f"{name}.json"
                    try:
                        raw = await self.storage.get_bytes(key)
                        parsed = json.loads(raw.decode("utf-8"))
                        (self.meta_dir / f"{name}.json").write_bytes(raw)
                        self._meta_cache[name] = parsed
                        synced_files.append(name)
                    except StorageObjectNotFoundError:
                        continue
                    except Exception as exc:
                        logger.warning("Failed syncing %s from volume: %s", key, exc)

                # Sync and safely extract custom node JS extension archive
                tar_key = (
                    f"{meta_prefix}/extensions.tar.gz" if meta_prefix else "extensions.tar.gz"
                )
                try:
                    tar_bytes = await self.storage.get_bytes(tar_key)
                    self._extract_extensions_archive(tar_bytes)
                    synced_files.append("extensions.tar.gz")
                except StorageObjectNotFoundError:
                    pass
                except Exception as exc:
                    logger.warning("Failed syncing %s: %s", tar_key, exc)

                if "object_info" in synced_files:
                    self._record_source_binding()

            await self._refresh_models_locked(force=force)
            await self._refresh_inputs_locked(force=force)

            return {
                "synced_meta_files": synced_files,
                "manifest": self.get_manifest(),
                "model_counts": {k: len(v) for k, v in self._model_files.items() if v},
                "input_count": len(self._input_files),
            }

    def _extract_extensions_archive(self, tar_bytes: bytes) -> None:
        """Safely extract custom-node JS extensions, rejecting path traversal."""
        self.extensions_dir.mkdir(parents=True, exist_ok=True)
        dest_root = self.extensions_dir.resolve()
        with tarfile.open(fileobj=BytesIO(tar_bytes), mode="r:gz") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                rel = member.name.lstrip("/")
                if not rel or ".." in Path(rel).parts:
                    logger.warning("Skipping unsafe tar member: %s", member.name)
                    continue
                target = (dest_root / rel).resolve()
                if dest_root not in target.parents:
                    logger.warning("Skipping tar member escaping bundle dir: %s", member.name)
                    continue
                extracted = tar.extractfile(member)
                if extracted is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(extracted.read())

    async def trigger_remote_introspect(
        self,
        timeout_seconds: float = 600.0,
        exec_timeout_seconds: float = 180.0,
        on_progress: Callable[[dict[str, Any]], Any] | None = None,
    ) -> dict[str, Any]:
        """Run a RunPod `introspect` job on a GPU worker and then pull `_meta` via S3.

        Decouples queue/cold-start wait (`timeout_seconds`, default 10 min) from active
        execution timeout (`exec_timeout_seconds`, default 3 min) so a slow first-ever
        image pull does not eat the worker's execution budget.
        """
        if self.runpod_client is None or not self.runpod_client.configured:
            raise RuntimeError("RunPod client is not configured for remote introspection.")

        started = time.monotonic()

        async def _emit(phase: str, **extra: Any) -> None:
            if on_progress is None:
                return
            evt = {
                "phase": phase,
                "elapsed_seconds": round(time.monotonic() - started, 1),
                **extra,
            }
            res = on_progress(evt)
            if inspect.isawaitable(res):
                await res

        await _emit("submitting", job_status="SUBMITTING")
        resp = await self.runpod_client.run({"mode": "introspect", "write_to_volume": True})
        status = str(resp.get("status") or "IN_QUEUE").upper()
        job_id = resp.get("id")
        in_progress_since: float | None = time.monotonic() if status == "IN_PROGRESS" else None
        await _emit(
            "running" if status == "IN_PROGRESS" else "queued",
            job_id=job_id,
            job_status=status,
        )

        if status in ("IN_QUEUE", "IN_PROGRESS") and job_id:
            queue_deadline = started + timeout_seconds
            while True:
                now = time.monotonic()
                if in_progress_since is None:
                    if now >= queue_deadline:
                        break
                else:
                    if now >= in_progress_since + exec_timeout_seconds:
                        break

                await asyncio.sleep(2.0)
                resp = await self.runpod_client.status(job_id)
                status = str(resp.get("status") or "").upper()
                if status == "IN_PROGRESS" and in_progress_since is None:
                    in_progress_since = time.monotonic()
                await _emit(
                    "running" if status == "IN_PROGRESS" else "queued",
                    job_id=job_id,
                    job_status=status,
                )
                if status in ("COMPLETED", "FAILED", "CANCELLED", "TIMED_OUT"):
                    break

        if status != "COMPLETED":
            err_detail = resp.get("error") if isinstance(resp, dict) else None
            delay_ms = resp.get("delayTime") if isinstance(resp, dict) else None
            delay_sec = round(float(delay_ms) / 1000.0) if isinstance(delay_ms, (int, float)) else None
            worker_id = resp.get("workerId") if isinstance(resp, dict) else None

            if status == "IN_PROGRESS":
                error_kind = "still_running"
                msg = (
                    "The RunPod worker started and is likely still finishing up. "
                    "Wait ~15–20 seconds and click 'Sync from Volume (0 GPU)' before retrying."
                )
            elif status == "IN_QUEUE":
                error_kind = "queued_timeout"
                mins = max(1, round(timeout_seconds / 60))
                msg = (
                    f"Still waiting for a GPU slot or first-time image pull after {mins} min. "
                    "You can retry, check 'Sync from Volume (0 GPU)', or purge the queue if it stays stuck."
                )
            else:
                error_kind = "worker_failed"
                msg = (
                    f"Introspection failed on RunPod ({status}): {err_detail}"
                    if err_detail
                    else f"Introspection stopped with status {status}."
                )

            tech = {
                "job_id": job_id,
                "status": status,
                "worker_id": worker_id,
                "delay_seconds": delay_sec,
                "raw": resp,
            }
            await _emit(
                "error",
                job_id=job_id,
                job_status=status,
                error=msg,
                error_kind=error_kind,
                error_details=tech,
            )
            exc = RuntimeError(msg)
            setattr(exc, "error_kind", error_kind)
            setattr(exc, "error_details", tech)
            raise exc

        await _emit("syncing", job_id=job_id, job_status=status)
        sync_result = await self.sync_from_volume(force=True)
        await _emit("completed", job_id=job_id, job_status=status)
        return {
            "introspect_response": resp.get("output"),
            "sync": sync_result,
        }

    async def _refresh_models_locked(self, force: bool = False) -> None:
        ttl = self.config.server.model_cache_ttl
        now = time.monotonic()
        if not force and self._model_cache_ts > 0 and (now - self._model_cache_ts) < ttl:
            return

        by_folder: dict[str, list[dict[str, Any]]] = {
            folder: [] for folder in DEFAULT_MODEL_FOLDERS
        }

        if self.storage.configured:
            models_prefix = self.config.volume.models_prefix
            try:
                objects = await self.storage.list_objects(models_prefix)
            except Exception as exc:
                logger.warning("Failed listing models from storage: %s", exc)
                if self._model_cache_ts > 0:
                    return
                objects = []

            prefix_strip = f"{models_prefix}/" if models_prefix else ""
            # Map volume subfolder -> canonical ComfyUI category
            sub_to_category: dict[str, tuple[str, frozenset[str]]] = {}
            for cat, (subdirs, exts) in DEFAULT_MODEL_FOLDERS.items():
                for sd in subdirs:
                    sub_to_category[sd] = (cat, exts)

            seen_per_cat: dict[str, set[str]] = {cat: set() for cat in DEFAULT_MODEL_FOLDERS}
            for obj in objects:
                rel = obj.key[len(prefix_strip) :] if prefix_strip and obj.key.startswith(prefix_strip) else obj.key
                parts = rel.split("/", 1)
                if len(parts) < 2:
                    continue
                top_dir, inner_rel = parts[0], parts[1]
                if not inner_rel:
                    continue
                base_name = os.path.basename(inner_rel)
                if base_name.startswith(".") or base_name.endswith((".part", ".lock")):
                    continue
                cat_info = sub_to_category.get(top_dir)
                if cat_info is None:
                    # Support custom model subfolders transparently
                    cat = top_dir
                    exts: frozenset[str] = frozenset()
                    by_folder.setdefault(cat, [])
                    seen_per_cat.setdefault(cat, set())
                else:
                    cat, exts = cat_info

                ext = os.path.splitext(inner_rel)[1].lower()
                if exts and ext not in exts:
                    continue
                if inner_rel in seen_per_cat[cat]:
                    continue
                seen_per_cat[cat].add(inner_rel)
                by_folder[cat].append(
                    {
                        "name": inner_rel,
                        "pathIndex": 0,
                        "modified": obj.last_modified,
                        "created": obj.last_modified,
                        "size": obj.size,
                    }
                )

            for cat in by_folder:
                by_folder[cat].sort(key=lambda item: item["name"])

        self._model_files = by_folder
        self._model_cache_ts = time.monotonic()

    async def _refresh_inputs_locked(self, force: bool = False) -> None:
        ttl = self.config.server.model_cache_ttl
        now = time.monotonic()
        if not force and self._input_cache_ts > 0 and (now - self._input_cache_ts) < ttl:
            return

        names: set[str] = set()
        # Local input directory
        local_in = self.config.server.input_dir
        if local_in.is_dir():
            for entry in local_in.iterdir():
                if entry.is_file() and not entry.name.startswith("."):
                    names.add(entry.name)

        # Remote Network Volume input prefix
        if self.storage.configured:
            in_prefix = self.config.volume.input_prefix
            try:
                objs = await self.storage.list_objects(in_prefix)
                strip = f"{in_prefix}/" if in_prefix else ""
                for obj in objs:
                    rel = obj.key[len(strip) :] if strip and obj.key.startswith(strip) else obj.key
                    if rel and not rel.startswith("."):
                        names.add(rel)
            except Exception as exc:
                logger.warning("Failed listing remote input files: %s", exc)

        self._input_files = sorted(names)
        self._input_cache_ts = time.monotonic()

    def invalidate_input_cache(self) -> None:
        self._input_cache_ts = 0.0

    def invalidate_model_cache(self) -> None:
        self._model_cache_ts = 0.0

    async def get_model_types(self) -> list[str]:
        async with self._lock:
            await self._refresh_models_locked()
            return list(self._model_files.keys())

    async def get_model_filenames(self, folder_name: str) -> list[str] | None:
        canonical = map_legacy_folder(folder_name)
        async with self._lock:
            await self._refresh_models_locked()
            if canonical not in self._model_files:
                return None
            return [entry["name"] for entry in self._model_files[canonical]]

    async def get_model_entries(self, folder_name: str) -> list[dict[str, Any]] | None:
        canonical = map_legacy_folder(folder_name)
        async with self._lock:
            await self._refresh_models_locked()
            if canonical not in self._model_files:
                return None
            return list(self._model_files[canonical])

    async def get_embeddings(self) -> list[str]:
        files = await self.get_model_filenames("embeddings")
        if files:
            return [os.path.splitext(f)[0] for f in files]
        cached = self._meta_cache.get("embeddings")
        return list(cached) if isinstance(cached, list) else []

    async def get_input_images(self) -> list[str]:
        async with self._lock:
            await self._refresh_inputs_locked()
            return [f for f in self._input_files if _is_image_filename(f)]

    async def get_object_info(self, node_class: str | None = None) -> dict[str, Any]:
        """Return `/object_info` patched with live S3 model & input file lists."""
        async with self._lock:
            await self._refresh_models_locked()
            await self._refresh_inputs_locked()
            model_lists = {
                cat: [entry["name"] for entry in entries]
                for cat, entries in self._model_files.items()
            }
            input_images = [f for f in self._input_files if _is_image_filename(f)]

        base_info = self._meta_cache.get("object_info")
        if not isinstance(base_info, dict) or not base_info:
            base_info = FALLBACK_OBJECT_INFO

        if node_class is not None:
            if node_class not in base_info:
                return {}
            target_items = {node_class: copy.deepcopy(base_info[node_class])}
        else:
            target_items = copy.deepcopy(base_info)

        # Patch every known model/image combo parameter with live volume listings
        for cls_name, node_def in target_items.items():
            if not isinstance(node_def, dict):
                continue
            inputs = node_def.get("input")
            if not isinstance(inputs, dict):
                continue
            for section in ("required", "optional"):
                sec_dict = inputs.get(section)
                if not isinstance(sec_dict, dict):
                    continue
                for param_name, spec in list(sec_dict.items()):
                    folder_key = self._node_folder_map.get((cls_name, param_name))
                    if folder_key is None:
                        continue
                    if folder_key == "__input_images__":
                        choices = input_images
                    else:
                        choices = model_lists.get(folder_key, [])
                        # Special case: VAELoader includes 'pixel_space' and 'taesd' style entries from worker if present
                        if cls_name == "VAELoader" and param_name == "vae_name":
                            existing = (
                                spec[0]
                                if isinstance(spec, list) and spec and isinstance(spec[0], list)
                                else []
                            )
                            builtin = [x for x in existing if x in ("pixel_space",) or str(x).startswith("tae")]
                            merged = list(dict.fromkeys(builtin + choices))
                            choices = merged
                    sec_dict[param_name] = _patch_input_spec(spec, choices)

        return target_items

    def get_extensions_list(self, web_root: Path | None = None) -> list[str]:
        """Return list of JS extension paths (core frontend + built-in remote UI + synced custom nodes)."""
        extensions: list[str] = []
        if web_root and web_root.is_dir():
            ext_root = web_root / "extensions"
            if ext_root.is_dir():
                for js in sorted(ext_root.rglob("*.js")):
                    rel = "/" + js.relative_to(web_root).as_posix()
                    extensions.append(rel)

        # Built-in ComfyUI Remote UI extension (setup wizard & corner readiness pill)
        builtin_ext = "/extensions/comfyui_remote/setup_wizard.js"
        if builtin_ext not in extensions:
            extensions.append(builtin_ext)

        # Synced custom node JS files from extensions_bundle/extensions/<pack>/...
        bundle_ext = self.extensions_dir / "extensions"
        if bundle_ext.is_dir():
            for js in sorted(bundle_ext.rglob("*.js")):
                rel = "/" + js.relative_to(self.extensions_dir).as_posix()
                if rel not in extensions:
                    extensions.append(rel)

        return extensions

    def resolve_bundled_extension_file(self, rel_path: str) -> Path | None:
        cleaned = rel_path.lstrip("/")
        if not cleaned or ".." in Path(cleaned).parts:
            return None
        candidate = (self.extensions_dir / "extensions" / cleaned).resolve()
        bundle_root = (self.extensions_dir / "extensions").resolve()
        if bundle_root not in candidate.parents:
            return None
        return candidate if candidate.is_file() else None

    def get_i18n(self) -> dict[str, Any]:
        val = self._meta_cache.get("i18n")
        return val if isinstance(val, dict) else {}

    def get_workflow_templates(self) -> dict[str, Any]:
        val = self._meta_cache.get("workflow_templates")
        return val if isinstance(val, dict) else {}

    def get_node_replacements(self) -> dict[str, Any]:
        val = self._meta_cache.get("node_replacements")
        return val if isinstance(val, dict) else {}

    def get_global_subgraphs(self) -> dict[str, Any]:
        val = self._meta_cache.get("global_subgraphs")
        return val if isinstance(val, dict) else {}

    def get_remote_system_stats(self) -> dict[str, Any] | None:
        val = self._meta_cache.get("system_stats")
        return val if isinstance(val, dict) else None

    def get_installed_nodes(self) -> dict[str, dict[str, Any]]:
        val = self._meta_cache.get("installed_nodes")
        return dict(val) if isinstance(val, dict) else {}

    def set_installed_nodes_cache(self, packs: dict[str, dict[str, Any]]) -> None:
        self._meta_cache["installed_nodes"] = dict(packs)
        try:
            (self.meta_dir / "installed_nodes.json").write_text(
                json.dumps(packs, separators=(",", ":")), encoding="utf-8"
            )
        except OSError as exc:
            logger.warning("Failed persisting installed_nodes.json locally: %s", exc)

    def get_import_fail_info(self) -> dict[str, dict[str, Any]]:
        val = self._meta_cache.get("import_fail_info")
        return dict(val) if isinstance(val, dict) else {}

    def set_import_fail_info_cache(self, info: dict[str, dict[str, Any]]) -> None:
        self._meta_cache["import_fail_info"] = dict(info)
        try:
            (self.meta_dir / "import_fail_info.json").write_text(
                json.dumps(info, separators=(",", ":")), encoding="utf-8"
            )
        except OSError as exc:
            logger.warning("Failed persisting import_fail_info.json locally: %s", exc)

    def get_nodes_revision(self) -> str | None:
        val = self._meta_cache.get("nodes_revision")
        if isinstance(val, dict) and val.get("revision"):
            return str(val["revision"])
        manifest = self.get_manifest()
        if isinstance(manifest, dict) and manifest.get("nodes_revision"):
            return str(manifest["nodes_revision"])
        return None
