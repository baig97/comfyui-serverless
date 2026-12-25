"""Tests for remote direct-to-volume model downloads & native ComfyUI host bridge."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from comfyui_remote.config import RemoteConfig, RunPodConfig, ServerConfig, VolumeS3Config
from comfyui_remote.model_downloader import sanitize_model_target, validate_model_url
from comfyui_remote.server import ComfyRemoteServer
from worker.handler import ComfyWorkerBridge


def test_model_url_and_path_validation() -> None:
    # Trusted hosts pass
    validate_model_url("https://huggingface.co/black-forest-labs/FLUX.1-schnell/resolve/main/flux1-schnell.safetensors")
    validate_model_url("https://civitai.com/api/download/models/12345")
    validate_model_url("https://civitai.red/api/download/models/12345")
    validate_model_url("https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth")

    # Untrusted host / plain HTTP rejected
    with pytest.raises(ValueError):
        validate_model_url("https://evil.example.com/model.safetensors")
    with pytest.raises(ValueError):
        validate_model_url("http://huggingface.co/org/repo/resolve/main/a.safetensors")
    with pytest.raises(ValueError):
        validate_model_url("file:///etc/passwd")

    # Legacy folder mapping & traversal defense
    req_dir, canon_dir, rel = sanitize_model_target("unet", "flux/flux1-dev.safetensors")
    assert req_dir == "unet"
    assert canon_dir == "diffusion_models"
    assert rel == "flux/flux1-dev.safetensors"

    _, canon_clip, _ = sanitize_model_target("clip", "t5xxl.safetensors")
    assert canon_clip == "text_encoders"

    with pytest.raises(ValueError):
        sanitize_model_target("../secrets", "a.safetensors")
    with pytest.raises(ValueError):
        sanitize_model_target("checkpoints", "../../etc/passwd")


async def test_worker_download_model_streams_resumes_and_atomically_renames(
    aiohttp_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMFY_REMOTE_ALLOW_LOCAL_MODEL_URL", "1")
    payload_bytes = b"A" * 2048 + b"B" * 2048
    range_headers_seen: list[str | None] = []

    async def handle_model_file(request: web.Request) -> web.StreamResponse:
        if request.rel_url.path == "/gated.safetensors":
            return web.Response(status=401, text="Unauthorized")
        rng = request.headers.get("Range")
        range_headers_seen.append(rng)
        if rng and rng.startswith("bytes="):
            start = int(rng[len("bytes=") :].split("-", 1)[0])
            chunk = payload_bytes[start:]
            return web.Response(
                status=206,
                body=chunk,
                headers={
                    "Content-Range": f"bytes {start}-{len(payload_bytes) - 1}/{len(payload_bytes)}",
                    "Content-Length": str(len(chunk)),
                },
            )
        return web.Response(
            status=200,
            body=payload_bytes,
            headers={"Content-Length": str(len(payload_bytes))},
        )

    app = web.Application()
    app.router.add_get("/model.safetensors", handle_model_file)
    app.router.add_get("/gated.safetensors", handle_model_file)
    srv = await aiohttp_server(app)
    base = f"http://{srv.host}:{srv.port}"

    vol_root = tmp_path / "runpod-volume"
    target_dir = vol_root / "models" / "diffusion_models"
    target_dir.mkdir(parents=True)
    # Seed first half in .part file to verify HTTP Range resume
    part_file = target_dir / ".flux_test.safetensors.part"
    part_file.write_bytes(payload_bytes[:2048])

    bridge = ComfyWorkerBridge(volume_root=vol_root)
    chunks = []
    async for evt in bridge.download_model(
        {
            "url": f"{base}/model.safetensors",
            "directory": "unet",  # Legacy alias -> diffusion_models
            "filename": "flux_test.safetensors",
            "resume": True,
        }
    ):
        chunks.append(evt)

    assert range_headers_seen == ["bytes=2048-"]
    assert any(c["kind"] == "download_progress" for c in chunks)
    final = chunks[-1]
    assert final["kind"] == "download_complete"
    assert final["directory"] == "diffusion_models"
    assert final["received_bytes"] == len(payload_bytes)
    assert final["already_existed"] is False

    final_file = target_dir / "flux_test.safetensors"
    assert final_file.read_bytes() == payload_bytes
    assert not part_file.exists()

    # Second call with overwrite=False completes immediately without hitting HTTP server
    second = [
        evt
        async for evt in bridge.download_model(
            {
                "url": f"{base}/model.safetensors",
                "directory": "unet",
                "filename": "flux_test.safetensors",
            }
        )
    ]
    assert len(second) == 1
    assert second[0]["already_existed"] is True
    assert len(range_headers_seen) == 1

    # Gated 401 surfaces clear error
    with pytest.raises(RuntimeError, match="unauthorized"):
        async for _ in bridge.download_model(
            {
                "url": f"{base}/gated.safetensors",
                "directory": "checkpoints",
                "filename": "gated.safetensors",
            }
        ):
            pass


class FakeRunPodDownloadServer:
    """Simulates RunPod Serverless `/run`, `/stream`, `/cancel` for `mode='download_model'`."""

    def __init__(self, volume_root: Path) -> None:
        self.volume_root = volume_root
        self.run_inputs: list[dict[str, Any]] = []
        self.cancelled_ids: list[str] = []
        self.slow_mode = False
        self._jobs: dict[str, dict[str, Any]] = {}

    def create_app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/v2/ep_dl/run", self.handle_run)
        app.router.add_get("/v2/ep_dl/stream/{job_id}", self.handle_stream)
        app.router.add_post("/v2/ep_dl/cancel/{job_id}", self.handle_cancel)
        app.router.add_get("/v2/ep_dl/health", self.handle_health)
        return app

    async def handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"workers": {"idle": 1, "running": 0}, "jobs": {"inQueue": 0}})

    async def handle_run(self, request: web.Request) -> web.Response:
        body = await request.json()
        job_input = body["input"]
        self.run_inputs.append(job_input)
        rp_id = f"rp-dl-{len(self.run_inputs)}"
        self._jobs[rp_id] = {
            "status": "IN_PROGRESS",
            "pending": [],
            "cancelled": False,
        }
        asyncio.create_task(self._simulate(rp_id, job_input))
        return web.json_response({"id": rp_id, "status": "IN_QUEUE"})

    async def _simulate(self, rp_id: str, job_input: dict[str, Any]) -> None:
        job = self._jobs[rp_id]
        directory = job_input["directory"]
        filename = job_input["filename"]
        total = 4000

        job["pending"].append(
            {
                "output": {
                    "kind": "download_progress",
                    "status": "downloading",
                    "directory": directory,
                    "filename": filename,
                    "received_bytes": 1500,
                    "total_bytes": total,
                    "progress": 1500 / total,
                }
            }
        )
        if self.slow_mode:
            for _ in range(40):
                if job["cancelled"]:
                    job["status"] = "CANCELLED"
                    return
                await asyncio.sleep(0.05)

        if job["cancelled"]:
            job["status"] = "CANCELLED"
            return

        # Write final model file into the shared volume so local S3/volume sync sees it!
        dest = self.volume_root / "models" / directory / filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"X" * total)

        job["pending"].append(
            {
                "output": {
                    "kind": "download_complete",
                    "status": "completed",
                    "directory": directory,
                    "filename": filename,
                    "received_bytes": total,
                    "total_bytes": total,
                    "progress": 1.0,
                }
            }
        )
        job["status"] = "COMPLETED"

    async def handle_stream(self, request: web.Request) -> web.Response:
        job = self._jobs[request.match_info["job_id"]]
        chunks = list(job["pending"])
        job["pending"].clear()
        return web.json_response({"id": request.match_info["job_id"], "status": job["status"], "stream": chunks})

    async def handle_cancel(self, request: web.Request) -> web.Response:
        jid = request.match_info["job_id"]
        self.cancelled_ids.append(jid)
        if jid in self._jobs:
            self._jobs[jid]["cancelled"] = True
            self._jobs[jid]["status"] = "CANCELLED"
        return web.json_response({"id": jid, "status": "CANCELLED"})


async def test_e2e_server_model_download_bridge_progress_pause_resume_cancel_and_refresh(
    aiohttp_server, aiohttp_client, tmp_path: Path
) -> None:
    vol_root = tmp_path / "vol"
    (vol_root / "models" / "diffusion_models").mkdir(parents=True)
    # Seed object_info with UNETLoader so we verify live combo refresh after download
    meta_dir = vol_root / "_meta"
    meta_dir.mkdir(parents=True)
    (meta_dir / "manifest.json").write_text(json.dumps({"schema_version": 2, "node_count": 1}), encoding="utf-8")
    (meta_dir / "object_info.json").write_text(
        json.dumps(
            {
                "UNETLoader": {
                    "input": {"required": {"unet_name": [[], {}]}},
                    "output": ["MODEL"],
                    "name": "UNETLoader",
                    "category": "loaders",
                }
            }
        ),
        encoding="utf-8",
    )

    fake_rp = FakeRunPodDownloadServer(vol_root)
    rp_srv = await aiohttp_server(fake_rp.create_app())

    cfg = RemoteConfig(
        runpod=RunPodConfig(
            api_key="rpa_test_key",
            endpoint_id="ep_dl",
            api_base_url=f"http://{rp_srv.host}:{rp_srv.port}/v2",
            stream_poll_interval=0.06,
        ),
        volume=VolumeS3Config(local_volume_root=str(vol_root)),
        server=ServerConfig(
            data_dir=tmp_path / "data",
            hf_token="hf_secret_test_token",
            auto_sync_on_startup=True,
        ),
    )
    server = ComfyRemoteServer(cfg)
    client = await aiohttp_client(server.app)

    # 1. Verify index.html injects remote_host_bridge.js in <head> before Vue boots
    root_resp = await client.get("/")
    assert root_resp.status == 200
    html = await root_resp.text()
    assert '<script src="/extensions/comfyui_remote/remote_host_bridge.js"></script>' in html
    assert html.index("remote_host_bridge.js") < html.index("</head>")

    bridge_resp = await client.get("/extensions/comfyui_remote/remote_host_bridge.js")
    assert bridge_resp.status == 200
    bridge_js = await bridge_resp.text()
    assert "__comfyDesktop2" in bridge_js
    assert "onDownloadProgress" in bridge_js

    # 2. Verify model is initially missing from /api/object_info/UNETLoader
    before_info = await (await client.get("/api/object_info/UNETLoader")).json()
    assert before_info["UNETLoader"]["input"]["required"]["unet_name"][0] == []

    # 3. Start SSE event listener and trigger download via native bridge endpoint
    sse_events: list[dict[str, Any]] = []

    async def read_sse() -> None:
        async with client.get("/api/remote/models/events") as resp:
            async for raw in resp.content:
                line = raw.decode("utf-8", errors="replace").strip()
                if line.startswith("data: "):
                    evt = json.loads(line[6:])
                    sse_events.append(evt)
                    if evt.get("status") == "completed":
                        return

    sse_task = asyncio.create_task(read_sse())
    await asyncio.sleep(0.05)

    dl_url = "https://huggingface.co/black-forest-labs/FLUX.1-dev/resolve/main/flux1-dev.safetensors"
    start_resp = await client.post(
        "/api/remote/models/download",
        json={"url": dl_url, "filename": "flux1-dev.safetensors", "directory": "unet"},
    )
    assert start_resp.status == 200
    start_data = await start_resp.json()
    assert start_data["ok"] is True
    assert start_data["directory"] == "unet"
    assert start_data["canonicalDirectory"] == "diffusion_models"

    await asyncio.wait_for(sse_task, timeout=5.0)
    statuses = [e["status"] for e in sse_events]
    assert "downloading" in statuses
    assert statuses[-1] == "completed"
    # Verify HF token was forwarded ONLY to huggingface.co worker job
    assert fake_rp.run_inputs[0]["hf_token"] == "hf_secret_test_token"
    assert fake_rp.run_inputs[0]["directory"] == "diffusion_models"

    # 4. Immediately after completion, /api/models & /api/object_info include the new model!
    models_list = await (await client.get("/api/models/diffusion_models")).json()
    assert "flux1-dev.safetensors" in models_list
    after_info = await (await client.get("/api/object_info/UNETLoader")).json()
    assert "flux1-dev.safetensors" in after_info["UNETLoader"]["input"]["required"]["unet_name"][0]

    # 5. Re-requesting an already-present model uses $0-GPU pre-check (no new RunPod job!)
    run_count_before = len(fake_rp.run_inputs)
    dup_resp = await client.post(
        "/api/remote/models/download",
        json={"url": dl_url, "filename": "flux1-dev.safetensors", "directory": "unet"},
    )
    assert dup_resp.status == 200
    await asyncio.sleep(0.15)
    assert len(fake_rp.run_inputs) == run_count_before

    # 6. Test Pause -> Resume -> Cancel controls on a slow download
    fake_rp.slow_mode = True
    dl2_url = "https://civitai.com/api/download/models/99999"
    r2 = await (
        await client.post(
            "/api/remote/models/download",
            json={"url": dl2_url, "filename": "slow_lora.safetensors", "directory": "loras"},
        )
    ).json()
    job2_id = r2["id"]
    await asyncio.sleep(0.15)

    # Active download appears in listModelDownloads() and /api/remote/models/status
    held = await (await client.get("/api/remote/models/downloads")).json()
    assert any(item["id"] == job2_id for item in held)
    dl_status = await (await client.get("/api/remote/models/status")).json()
    assert dl_status["active_count"] >= 1
    assert dl_status["phase"] in ("queued", "downloading", "initializing", "running")

    # Pause cancels RunPod job & marks paused
    p_res = await (await client.post(f"/api/remote/models/downloads/{job2_id}/pause")).json()
    assert p_res["ok"] is True
    assert len(fake_rp.cancelled_ids) >= 1
    held_paused = await (await client.get("/api/remote/models/downloads")).json()
    assert any(item["id"] == job2_id and item["status"] == "paused" for item in held_paused)

    # Resume restarts job with resume=True, then Cancel terminates it
    res_res = await (await client.post(f"/api/remote/models/downloads/{job2_id}/resume")).json()
    assert res_res["ok"] is True
    await asyncio.sleep(0.1)
    assert fake_rp.run_inputs[-1]["resume"] is True
    assert "hf_token" not in fake_rp.run_inputs[-1]  # HF token never sent to CivitAI!

    can_res = await (await client.post(f"/api/remote/models/downloads/{job2_id}/cancel")).json()
    assert can_res["ok"] is True
    held_after = await (await client.get("/api/remote/models/downloads")).json()
    assert not any(item["id"] == job2_id for item in held_after)

    await client.close()
