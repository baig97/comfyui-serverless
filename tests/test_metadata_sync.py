"""Tests for MetadataSyncService: S3 model discovery, object_info patching, and extension bundle security."""

from __future__ import annotations

import json
import tarfile
from io import BytesIO
from pathlib import Path

from comfyui_remote.config import RemoteConfig, RunPodConfig, ServerConfig, VolumeS3Config
from comfyui_remote.metadata_sync import MetadataSyncService
from comfyui_remote.storage import LocalVolumeStorage
from tests.conftest import make_png_bytes, seed_sample_volume


def _make_tar_gz(files: dict[str, bytes]) -> bytes:
    buf = BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    return buf.getvalue()


async def test_live_model_discovery_and_legacy_mapping(tmp_path: Path) -> None:
    vol_dir = tmp_path / "volume"
    seed_sample_volume(vol_dir)

    cfg = RemoteConfig(
        volume=VolumeS3Config(local_volume_root=str(vol_dir)),
        server=ServerConfig(data_dir=tmp_path / "data"),
    )
    cfg.server.ensure_directories()
    storage = LocalVolumeStorage(vol_dir)
    meta = MetadataSyncService(cfg, storage)

    ckpts = await meta.get_model_filenames("checkpoints")
    assert ckpts == ["flux1-dev.safetensors", "sdxl/juggernaut_v9.safetensors"]

    # Legacy alias 'unet' -> 'diffusion_models', 'clip' -> 'text_encoders'
    assert await meta.get_model_filenames("unet") == ["flux_unet.gguf"]
    assert await meta.get_model_filenames("diffusion_models") == ["flux_unet.gguf"]
    assert await meta.get_model_filenames("clip") == ["t5xxl_fp8.safetensors"]
    assert await meta.get_embeddings() == ["bad_hands"]


async def test_object_info_patching_v1_v3_and_custom_overrides(tmp_path: Path) -> None:
    vol_dir = tmp_path / "volume"
    seed_sample_volume(vol_dir)

    # Seed background_removal & geometry_estimation models (ComfyUI 0.50+ nodes)
    (vol_dir / "models" / "background_removal").mkdir(parents=True, exist_ok=True)
    (vol_dir / "models" / "background_removal" / "birefnet.safetensors").write_bytes(b"br")
    (vol_dir / "models" / "geometry_estimation").mkdir(parents=True, exist_ok=True)
    (vol_dir / "models" / "geometry_estimation" / "moge_2.safetensors").write_bytes(b"mg")

    # Seed an input image on the remote volume
    (vol_dir / "input").mkdir(parents=True, exist_ok=True)
    (vol_dir / "input" / "hero.png").write_bytes(make_png_bytes())

    # Seed _meta/object_info.json containing both V1 and V3 node schemas + custom node
    meta_dir = vol_dir / "_meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    remote_object_info = {
        "CheckpointLoaderSimple": {
            "input": {"required": {"ckpt_name": [["stale.safetensors"], {}]}},
            "output": ["MODEL", "CLIP", "VAE"],
        },
        "LoraLoader": {
            "input": {"required": {"lora_name": ["COMBO", {"options": ["old_lora.safetensors"]}]}},
            "output": ["MODEL", "CLIP"],
        },
        "VAELoader": {
            "input": {"required": {"vae_name": [["pixel_space", "taesd", "old_vae.safetensors"], {}]}},
            "output": ["VAE"],
        },
        "LoadBackgroundRemovalModel": {
            "input": {"required": {"bg_removal_name": ["COMBO", {"options": []}]}},
            "output": ["BG_REMOVAL_MODEL"],
        },
        "LoadMoGeModel": {
            "input": {"required": {"model_name": ["COMBO", {"options": []}]}},
            "output": ["MOGE_MODEL"],
        },
        "LoadImage": {
            "input": {"required": {"image": [["stale_img.png"], {"image_upload": True}]}},
            "output": ["IMAGE", "MASK"],
        },
        "CustomWeightNode": {
            "input": {"required": {"custom_lora": [["none"], {}]}},
            "output": ["MODEL"],
        },
    }
    (meta_dir / "object_info.json").write_text(json.dumps(remote_object_info), encoding="utf-8")
    (meta_dir / "manifest.json").write_text(
        json.dumps({"schema_version": 1, "node_count": 5}), encoding="utf-8"
    )

    # Seed extensions.tar.gz containing one valid extension and one path-traversal attack
    tar_bytes = _make_tar_gz(
        {
            "extensions/my_pack/widget.js": b"console.log('ok');",
            "../../evil.js": b"alert('pwn');",
            "/etc/passwd": b"root:x:0:0",
        }
    )
    (meta_dir / "extensions.tar.gz").write_bytes(tar_bytes)

    cfg = RemoteConfig(
        volume=VolumeS3Config(local_volume_root=str(vol_dir)),
        server=ServerConfig(
            data_dir=tmp_path / "data",
            model_input_overrides={"CustomWeightNode.custom_lora": "loras"},
        ),
    )
    cfg.server.ensure_directories()
    meta = MetadataSyncService(cfg, LocalVolumeStorage(vol_dir))
    sync_summary = await meta.sync_from_volume(force=True)

    assert "object_info" in sync_summary["synced_meta_files"]
    assert "extensions.tar.gz" in sync_summary["synced_meta_files"]
    assert meta.has_remote_snapshot() is True

    # Verify traversal files were NOT extracted
    assert not (tmp_path / "evil.js").exists()
    valid_ext = meta.resolve_bundled_extension_file("my_pack/widget.js")
    assert valid_ext is not None and valid_ext.read_bytes() == b"console.log('ok');"
    assert meta.resolve_bundled_extension_file("../evil.js") is None
    assert "/extensions/my_pack/widget.js" in meta.get_extensions_list()

    # Verify live S3 lists patched into V1, V3, VAELoader (preserving built-ins), LoadImage, and custom overrides
    patched = await meta.get_object_info()
    assert patched["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0] == [
        "flux1-dev.safetensors",
        "sdxl/juggernaut_v9.safetensors",
    ]
    assert patched["LoraLoader"]["input"]["required"]["lora_name"][1]["options"] == [
        "detail_tweaker.safetensors"
    ]
    assert patched["VAELoader"]["input"]["required"]["vae_name"][0] == [
        "pixel_space",
        "taesd",
        "sdxl_vae.safetensors",
    ]
    assert patched["LoadImage"]["input"]["required"]["image"][0] == ["hero.png"]
    assert patched["LoadBackgroundRemovalModel"]["input"]["required"]["bg_removal_name"][1]["options"] == [
        "birefnet.safetensors"
    ]
    assert patched["LoadMoGeModel"]["input"]["required"]["model_name"][1]["options"] == [
        "moge_2.safetensors"
    ]
    assert patched["CustomWeightNode"]["input"]["required"]["custom_lora"][0] == [
        "detail_tweaker.safetensors"
    ]


async def test_source_binding_and_clear_deployment_cache(tmp_path: Path) -> None:
    vol_root = tmp_path / "vol"
    meta_src = vol_root / "_meta"
    meta_src.mkdir(parents=True)
    (meta_src / "object_info.json").write_text(
        json.dumps({"SaveImage": {"input": {"required": {}}, "output": [], "output_node": True}}),
        encoding="utf-8",
    )
    (meta_src / "manifest.json").write_text(
        json.dumps({"node_count": 1}), encoding="utf-8"
    )

    data_dir = tmp_path / "data"
    user_wf = data_dir / "user" / "default" / "workflows" / "keep.json"
    user_wf.parent.mkdir(parents=True)
    user_wf.write_text('{"keep": true}', encoding="utf-8")

    cfg = RemoteConfig(
        runpod=RunPodConfig(endpoint_id="ep-111"),
        volume=VolumeS3Config(volume_id="vol-111", local_volume_root=str(vol_root)),
        server=ServerConfig(data_dir=data_dir),
    )
    storage = LocalVolumeStorage(vol_root)
    svc = MetadataSyncService(cfg, storage)

    await svc.sync_from_volume(force=True)
    binding = svc.get_source_binding()
    assert binding is not None
    assert binding["volume_id"] == "vol-111"
    assert binding["endpoint_id"] == "ep-111"
    assert svc.has_remote_snapshot(expected_volume_id="vol-111") is True
    assert svc.has_remote_snapshot(expected_volume_id="vol-999") is False

    # Create a bundled extension file to confirm clear_deployment_cache removes it too
    ext_file = svc.extensions_dir / "custom_pack" / "index.js"
    ext_file.parent.mkdir(parents=True)
    ext_file.write_text("console.log('hi');", encoding="utf-8")

    assert svc.has_cached_deployment_meta() is True
    svc.clear_deployment_cache()
    assert svc.has_cached_deployment_meta() is False
    assert svc.has_remote_snapshot() is False
    assert svc.get_source_binding() is None
    assert not (svc.meta_dir / "object_info.json").exists()
    assert not (svc.meta_dir / "source_binding.json").exists()
    assert not svc.extensions_dir.exists()
    # User workflows must remain untouched
    assert user_wf.read_text(encoding="utf-8") == '{"keep": true}'


async def test_introspect_decouples_queue_wait_and_reports_friendly_error_kind(
    tmp_path: Path, monkeypatch
) -> None:
    import inspect
    from comfyui_remote.metadata_sync import MetadataSyncService

    sig = inspect.signature(MetadataSyncService.trigger_remote_introspect)
    assert sig.parameters["timeout_seconds"].default == 600.0

    class _FakeRunPod:
        configured = True

        def __init__(self, statuses: list[dict[str, object]]) -> None:
            self._statuses = list(statuses)

        async def run(self, payload: dict[str, object]) -> dict[str, object]:
            return {"id": "job-intro-1", "status": "IN_QUEUE"}

        async def status(self, job_id: str) -> dict[str, object]:
            return self._statuses.pop(0) if len(self._statuses) > 1 else self._statuses[0]

    # Avoid real 2s sleeps during test
    async def _fast_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr("comfyui_remote.metadata_sync.asyncio.sleep", _fast_sleep)

    cfg = RemoteConfig(
        runpod=RunPodConfig(endpoint_id="ep-1"),
        volume=VolumeS3Config(volume_id="vol-1", local_volume_root=str(tmp_path / "v")),
        server=ServerConfig(data_dir=tmp_path / "d"),
    )
    storage = LocalVolumeStorage(tmp_path / "v")

    # Case 1: Worker enters IN_PROGRESS and is still running past exec_timeout -> `still_running`
    svc1 = MetadataSyncService(
        cfg,
        storage,
        runpod_client=_FakeRunPod(
            [{"id": "job-intro-1", "status": "IN_PROGRESS", "delayTime": 359040, "workerId": "w-9"}]
        ),
    )
    try:
        await svc1.trigger_remote_introspect(timeout_seconds=5.0, exec_timeout_seconds=0.0)
        raise AssertionError("Expected RuntimeError")
    except RuntimeError as exc:
        assert getattr(exc, "error_kind", None) == "still_running"
        assert "Sync from Volume (0 GPU)" in str(exc)
        assert getattr(exc, "error_details", {}).get("worker_id") == "w-9"
        assert getattr(exc, "error_details", {}).get("delay_seconds") == 359

    # Case 2: Stuck IN_QUEUE past queue timeout -> `queued_timeout`
    svc2 = MetadataSyncService(
        cfg,
        storage,
        runpod_client=_FakeRunPod([{"id": "job-intro-2", "status": "IN_QUEUE"}]),
    )
    try:
        await svc2.trigger_remote_introspect(timeout_seconds=0.0, exec_timeout_seconds=1.0)
        raise AssertionError("Expected RuntimeError")
    except RuntimeError as exc:
        assert getattr(exc, "error_kind", None) == "queued_timeout"
        assert "purge the queue" in str(exc).lower()
