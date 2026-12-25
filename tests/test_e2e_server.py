"""Full End-to-End Integration Tests:
Real ComfyRemoteServer + Real comfyui-frontend-package + Local Volume Storage +
Fake RunPod Serverless API v2 executing realistic streaming jobs, previews, outputs,
cancellations, error propagation, and restart persistence.
"""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import uuid
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from comfyui_remote.config import RemoteConfig, RunPodConfig, ServerConfig, VolumeS3Config
from comfyui_remote.protocol import BinaryEventTypes
from comfyui_remote.server import ComfyRemoteServer
from tests.conftest import make_png_bytes, seed_sample_volume


class FakeRunPodServerless:
    """In-process RunPod Serverless API v2 simulator writing outputs to the shared volume."""

    def __init__(self, volume_root: Path) -> None:
        self.volume_root = volume_root
        self.jobs: dict[str, dict[str, Any]] = {}
        self.cancelled_ids: list[str] = []
        self.slow_mode = False
        self.fail_validation = False

    def create_app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/v2/ep_test/run", self.handle_run)
        app.router.add_post("/v2/ep_test/runsync", self.handle_runsync)
        app.router.add_get("/v2/ep_test/stream/{job_id}", self.handle_stream)
        app.router.add_get("/v2/ep_test/status/{job_id}", self.handle_status)
        app.router.add_post("/v2/ep_test/cancel/{job_id}", self.handle_cancel)
        app.router.add_get("/v2/ep_test/health", self.handle_health)
        return app

    async def handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"workers": {"idle": 1, "running": 0, "ready": 1}, "jobs": {"inQueue": 0}})

    async def handle_runsync(self, request: web.Request) -> web.Response:
        body = await request.json()
        job_input = body.get("input") or {}
        if job_input.get("mode") == "introspect":
            meta_dir = self.volume_root / "_meta"
            meta_dir.mkdir(parents=True, exist_ok=True)
            manifest = {"schema_version": 1, "generated_at": 1700000000, "node_count": 2, "extension_count": 0}
            (meta_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (meta_dir / "object_info.json").write_text(
                json.dumps(
                    {
                        "CheckpointLoaderSimple": {
                            "input": {"required": {"ckpt_name": [[], {}]}},
                            "output": ["MODEL", "CLIP", "VAE"],
                            "name": "CheckpointLoaderSimple",
                            "category": "loaders",
                        },
                        "LoadImage": {
                            "input": {"required": {"image": [[], {"image_upload": True}]}},
                            "output": ["IMAGE", "MASK"],
                            "name": "LoadImage",
                            "category": "image",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (meta_dir / "system_stats.json").write_text(
                json.dumps(
                    {
                        "system": {"comfyui_version": "0.3.99", "pytorch_version": "2.8.0"},
                        "devices": [{"name": "NVIDIA A100 80GB", "type": "cuda", "index": 0, "vram_total": 80000000000}],
                    }
                ),
                encoding="utf-8",
            )
            return web.json_response(
                {"id": "rp-intro-1", "status": "COMPLETED", "output": [{"kind": "introspect_complete", "manifest": manifest}]}
            )
        return web.json_response({"id": "rp-sync-1", "status": "COMPLETED", "output": {}})

    async def handle_run(self, request: web.Request) -> web.Response:
        body = await request.json()
        job_input = body["input"]
        if job_input.get("mode") == "introspect":
            return await self.handle_runsync(request)
        rp_id = f"rp-{uuid.uuid4().hex[:8]}"
        pid = job_input["prompt_id"]
        self.jobs[rp_id] = {
            "status": "IN_PROGRESS",
            "pending_chunks": [],
            "all_chunks": [],
            "prompt_id": pid,
            "cancelled": False,
        }
        asyncio.create_task(self._simulate_worker(rp_id, pid))
        return web.json_response({"id": rp_id, "status": "IN_QUEUE"})

    async def _simulate_worker(self, rp_id: str, pid: str) -> None:
        job = self.jobs[rp_id]

        def push(chunk: dict[str, Any]) -> None:
            job["pending_chunks"].append({"output": chunk})
            job["all_chunks"].append(chunk)

        if self.fail_validation:
            push(
                {
                    "kind": "validation_error",
                    "status_code": 400,
                    "error": {"type": "value_not_in_list", "message": "Model missing", "details": "bad.safetensors"},
                    "node_errors": {"4": {"class_type": "CheckpointLoaderSimple", "errors": []}},
                }
            )
            job["status"] = "COMPLETED"
            return

        push({"kind": "ws_event", "event": "execution_start", "data": {"prompt_id": pid}})
        push({"kind": "ws_event", "event": "executing", "data": {"node": "3", "prompt_id": pid}})

        if self.slow_mode:
            for step in range(1, 30):
                if job["cancelled"]:
                    job["status"] = "CANCELLED"
                    return
                push(
                    {
                        "kind": "ws_event",
                        "event": "progress_state",
                        "data": {"prompt_id": pid, "nodes": {"3": {"value": step, "max": 30, "state": "running"}}},
                    }
                )
                await asyncio.sleep(0.05)

        # Emit progress + preview image
        push(
            {
                "kind": "ws_event",
                "event": "progress_state",
                "data": {"prompt_id": pid, "nodes": {"3": {"value": 1, "max": 2, "state": "running"}}},
            }
        )
        preview_bytes = make_png_bytes(16, 16, color=(0, 200, 100, 255))
        push(
            {
                "kind": "preview",
                "image_type": "PNG",
                "image_b64": base64.b64encode(preview_bytes).decode("ascii"),
                "metadata": {"node_id": "3", "prompt_id": pid},
            }
        )
        await asyncio.sleep(0.05)

        # Write real generated PNG to the shared volume's output directory
        out_name = f"ComfyUI_{pid[:8]}_00001_.png"
        out_path = self.volume_root / "output" / out_name
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(make_png_bytes(64, 64, color=(42, 128, 255, 255), metadata={"prompt": "{}"}))

        node_out = {"images": [{"filename": out_name, "subfolder": "", "type": "output"}]}
        push({"kind": "ws_event", "event": "executed", "data": {"node": "9", "prompt_id": pid, "output": node_out}})
        push({"kind": "ws_event", "event": "execution_success", "data": {"prompt_id": pid}})
        push(
            {
                "kind": "complete",
                "prompt_id": pid,
                "success": True,
                "interrupted": False,
                "error": None,
                "outputs": {"9": node_out},
                "meta": {"9": {"node_id": "9"}},
            }
        )
        job["status"] = "COMPLETED"

    async def handle_stream(self, request: web.Request) -> web.Response:
        rp_id = request.match_info["job_id"]
        job = self.jobs[rp_id]
        drained = list(job["pending_chunks"])
        job["pending_chunks"].clear()
        return web.json_response({"status": job["status"], "stream": drained})

    async def handle_status(self, request: web.Request) -> web.Response:
        rp_id = request.match_info["job_id"]
        job = self.jobs[rp_id]
        return web.json_response({"id": rp_id, "status": job["status"], "output": job["all_chunks"]})

    async def handle_cancel(self, request: web.Request) -> web.Response:
        rp_id = request.match_info["job_id"]
        job = self.jobs[rp_id]
        job["cancelled"] = True
        job["status"] = "CANCELLED"
        self.cancelled_ids.append(rp_id)
        return web.json_response({"id": rp_id, "status": "CANCELLED"})


def _make_config(tmp_path: Path, vol_dir: Path, rp_host: str, rp_port: int) -> RemoteConfig:
    return RemoteConfig(
        runpod=RunPodConfig(
            api_key="rpa_test",
            endpoint_id="ep_test",
            api_base_url=f"http://{rp_host}:{rp_port}/v2",
            stream_poll_interval=0.06,
            job_timeout_seconds=10.0,
        ),
        volume=VolumeS3Config(local_volume_root=str(vol_dir)),
        server=ServerConfig(
            data_dir=tmp_path / "proxy_data",
            model_cache_ttl=0.0,
            auto_sync_on_startup=True,
        ),
    )


async def test_e2e_frontend_upload_execute_preview_view_and_restart(
    aiohttp_server, aiohttp_client, tmp_path: Path
) -> None:
    vol_dir = tmp_path / "volume"
    seed_sample_volume(vol_dir)

    fake_rp = FakeRunPodServerless(vol_dir)
    rp_srv = await aiohttp_server(fake_rp.create_app())

    cfg = _make_config(tmp_path, vol_dir, rp_srv.host, rp_srv.port)
    proxy = ComfyRemoteServer(cfg)
    client = await aiohttp_client(proxy.app)

    # 1. Real ComfyUI frontend SPA loads at / AND its Vite /assets/*.js bundle returns 200 OK
    resp = await client.get("/")
    assert resp.status == 200
    html = await resp.text()
    assert "<html" in html.lower() or "<!doctype html" in html.lower()
    import re
    asset_match = re.search(r'(?:src|href)=["\']\.?(/assets/[^"\']+\.js)["\']', html)
    assert asset_match is not None, "Expected Vite JS bundle under /assets/ in index.html"
    js_resp = await client.get(asset_match.group(1))
    assert js_resp.status == 200
    assert "javascript" in js_resp.headers.get("Content-Type", "").lower()

    # Core workflow templates index loads cleanly (no 404 console error)
    tpl_resp = await client.get("/templates/index.json")
    assert tpl_resp.status == 200

    # 2. Feature flags confirm assets are explicitly disabled
    feat_resp = await client.get("/api/features")
    assert feat_resp.status == 200
    features = await feat_resp.json()
    assert features["assets"] is False
    assert features["supports_preview_metadata"] is True

    # 3. Assets endpoints explicitly return 503 SERVICE_DISABLED
    assets_resp = await client.get("/api/assets")
    assert assets_resp.status == 503
    assert (await assets_resp.json())["code"] == "SERVICE_DISABLED"

    # 4. Trigger remote introspect -> syncs remote GPU stats & node schemas
    intro_resp = await client.post("/api/remote/introspect")
    assert intro_resp.status == 200
    assert (await intro_resp.json())["ok"] is True

    stats = await (await client.get("/api/system_stats")).json()
    assert stats["devices"][0]["name"] == "NVIDIA A100 80GB"

    # 5. Upload an input image -> lands on volume and shows up live in LoadImage /object_info
    form = aiohttp.FormData()
    form.add_field("image", make_png_bytes(), filename="input_ref.png", content_type="image/png")
    up_resp = await client.post("/api/upload/image", data=form)
    assert up_resp.status == 200
    assert (vol_dir / "input" / "input_ref.png").is_file()

    obj_info = await (await client.get("/api/object_info")).json()
    assert "flux1-dev.safetensors" in obj_info["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0]
    assert "input_ref.png" in obj_info["LoadImage"]["input"]["required"]["image"][0]

    # 6. Connect WebSocket, negotiate feature_flags, submit prompt, and collect live events + binary preview
    cid = "browser-session-1"
    prompt_id = str(uuid.uuid4())
    received_events: list[tuple[str, Any]] = []
    received_binary: list[bytes] = []

    async with client.ws_connect(f"/ws?clientId={cid}") as ws:
        # Initial status frame
        first = await ws.receive_json(timeout=3.0)
        assert first["type"] == "status"

        # Feature flag negotiation
        await ws.send_json({"type": "feature_flags", "data": {"supports_preview_metadata": True}})
        ff_reply = await ws.receive_json(timeout=3.0)
        assert ff_reply["type"] == "feature_flags"
        assert ff_reply["data"]["assets"] is False

        # Submit prompt
        prompt_payload = {
            "prompt_id": prompt_id,
            "client_id": cid,
            "prompt": {
                "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "flux1-dev.safetensors"}},
                "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "ComfyUI"}},
            },
            "extra_data": {"extra_pnginfo": {"workflow": {"id": "wf-e2e"}}},
        }
        p_resp = await client.post("/api/prompt", json=prompt_payload)
        assert p_resp.status == 200
        assert (await p_resp.json())["prompt_id"] == prompt_id

        # Read WS stream until executing(node=None) arrives
        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            msg = await ws.receive(timeout=3.0)
            if msg.type == aiohttp.WSMsgType.TEXT:
                ev = json.loads(msg.data)
                received_events.append((ev["type"], ev["data"]))
                if ev["type"] == "executing" and ev["data"].get("node") is None and ev["data"].get("prompt_id") == prompt_id:
                    break
            elif msg.type == aiohttp.WSMsgType.BINARY:
                received_binary.append(msg.data)

    event_names = [e[0] for e in received_events]
    assert "execution_start" in event_names
    assert "progress_state" in event_names
    assert "executed" in event_names
    assert "execution_success" in event_names

    # Verify binary preview frame has PREVIEW_IMAGE_WITH_METADATA header (4)
    assert len(received_binary) == 1
    ev_code, meta_len = struct.unpack(">II", received_binary[0][:8])
    assert ev_code == int(BinaryEventTypes.PREVIEW_IMAGE_WITH_METADATA)
    meta = json.loads(received_binary[0][8 : 8 + meta_len].decode("utf-8"))
    assert meta["node_id"] == "3"
    assert meta["image_type"] == "image/png"

    # 7. Generated image is immediately viewable via /api/view (synced from volume)
    expected_out = f"ComfyUI_{prompt_id[:8]}_00001_.png"
    view_resp = await client.get(f"/api/view?filename={expected_out}&type=output")
    assert view_resp.status == 200
    assert view_resp.headers["Content-Type"] == "image/png"
    assert len(await view_resp.read()) > 50

    # 8. Check /api/history and /api/jobs
    hist = await (await client.get(f"/api/history/{prompt_id}")).json()
    assert hist[prompt_id]["status"]["status_str"] == "success"
    assert hist[prompt_id]["outputs"]["9"]["images"][0]["filename"] == expected_out

    jobs_resp = await (await client.get("/api/jobs?workflow_id=wf-e2e")).json()
    assert jobs_resp["pagination"]["total"] == 1
    assert jobs_resp["jobs"][0]["status"] == "completed"
    assert jobs_resp["jobs"][0]["preview_output"]["filename"] == expected_out

    # 9. Remote status endpoint & internal logs work
    rem_status = await (await client.get("/api/remote/status")).json()
    assert rem_status["assets_enabled"] is False
    assert rem_status["storage"]["ok"] is True
    assert rem_status["runpod"]["ok"] is True

    logs_resp = await client.get("/internal/logs")
    assert logs_resp.status == 200

    # 10. Restart persistence: create a brand new ComfyRemoteServer pointing to same data_dir
    await client.close()
    proxy2 = ComfyRemoteServer(cfg)
    client2 = await aiohttp_client(proxy2.app)
    hist2 = await (await client2.get(f"/api/history/{prompt_id}")).json()
    assert prompt_id in hist2
    assert hist2[prompt_id]["outputs"]["9"]["images"][0]["filename"] == expected_out
    await client2.close()


async def test_e2e_cancellation_and_validation_error_and_csrf(
    aiohttp_server, aiohttp_client, tmp_path: Path
) -> None:
    vol_dir = tmp_path / "volume"
    vol_dir.mkdir()

    fake_rp = FakeRunPodServerless(vol_dir)
    fake_rp.slow_mode = True
    rp_srv = await aiohttp_server(fake_rp.create_app())

    cfg = _make_config(tmp_path, vol_dir, rp_srv.host, rp_srv.port)
    proxy = ComfyRemoteServer(cfg)
    client = await aiohttp_client(proxy.app)

    # 1. Cross-site CSRF header rejected with 403
    csrf_resp = await client.post("/api/prompt", json={}, headers={"Sec-Fetch-Site": "cross-site"})
    assert csrf_resp.status == 403

    # 2. Submit slow job, then cancel via /api/jobs/{id}/cancel
    pid = str(uuid.uuid4())
    async with client.ws_connect("/ws?clientId=c1") as ws:
        await ws.receive_json(timeout=2.0)
        resp = await client.post(
            "/api/prompt",
            json={"prompt_id": pid, "client_id": "c1", "prompt": {"3": {"class_type": "KSampler", "inputs": {}}}},
        )
        assert resp.status == 200

        # Wait until running on fake RunPod
        for _ in range(30):
            if fake_rp.jobs:
                break
            await asyncio.sleep(0.03)
        assert len(fake_rp.jobs) == 1

        cancel_resp = await client.post(f"/api/jobs/{pid}/cancel")
        assert cancel_resp.status == 200
        assert (await cancel_resp.json())["cancelled"] is True

        # Wait for history to record cancelled job
        for _ in range(40):
            job_r = await client.get(f"/api/jobs/{pid}")
            if job_r.status == 200 and (await job_r.json())["status"] == "cancelled":
                break
            await asyncio.sleep(0.05)

        job_detail = await (await client.get(f"/api/jobs/{pid}")).json()
        assert job_detail["status"] == "cancelled"
        assert len(fake_rp.cancelled_ids) == 1

    # 3. Validation error from remote worker -> failed job with execution_error
    fake_rp.slow_mode = False
    fake_rp.fail_validation = True
    pid_err = str(uuid.uuid4())
    await client.post(
        "/api/prompt",
        json={"prompt_id": pid_err, "client_id": "c1", "prompt": {"4": {"class_type": "CheckpointLoaderSimple", "inputs": {}}}},
    )
    for _ in range(40):
        jr = await client.get(f"/api/jobs/{pid_err}")
        if jr.status == 200 and (await jr.json())["status"] == "failed":
            break
        await asyncio.sleep(0.05)

    failed_job = await (await client.get(f"/api/jobs/{pid_err}")).json()
    assert failed_job["status"] == "failed"
    assert failed_job["execution_error"]["exception_type"] == "value_not_in_list"
    await client.close()


async def test_e2e_cold_start_queue_wait_does_not_eat_execution_timeout(
    aiohttp_server, aiohttp_client, tmp_path: Path
) -> None:
    """IN_QUEUE cold-start wait uses `queue_timeout_seconds`, not `job_timeout_seconds`."""
    vol_dir = tmp_path / "volume"
    seed_sample_volume(vol_dir)

    jobs: dict[str, dict[str, Any]] = {}

    async def handle_run(request: web.Request) -> web.Response:
        body = await request.json()
        pid = body["input"]["prompt_id"]
        rp_id = "rp-cold-1"
        jobs[rp_id] = {"status": "IN_QUEUE", "pending": []}

        async def _sim() -> None:
            # Stay IN_QUEUE longer than job_timeout_seconds (0.35s > 0.25s)
            await asyncio.sleep(0.35)
            jobs[rp_id]["status"] = "IN_PROGRESS"
            jobs[rp_id]["pending"].append(
                {"output": {"kind": "ws_event", "event": "execution_start", "data": {"prompt_id": pid}}}
            )
            await asyncio.sleep(0.08)
            jobs[rp_id]["pending"].append(
                {"output": {"kind": "complete", "success": True, "outputs": {}, "meta": {}}}
            )
            jobs[rp_id]["status"] = "COMPLETED"

        asyncio.create_task(_sim())
        return web.json_response({"id": rp_id, "status": "IN_QUEUE"})

    async def handle_stream(request: web.Request) -> web.Response:
        j = jobs[request.match_info["job_id"]]
        chunks = list(j["pending"])
        j["pending"].clear()
        return web.json_response({"id": request.match_info["job_id"], "status": j["status"], "stream": chunks})

    async def handle_health(request: web.Request) -> web.Response:
        return web.json_response({"workers": {"idle": 0, "initializing": 1}, "jobs": {"inQueue": 1}})

    rp_app = web.Application()
    rp_app.router.add_post("/v2/ep_cold/run", handle_run)
    rp_app.router.add_get("/v2/ep_cold/stream/{job_id}", handle_stream)
    rp_app.router.add_get("/v2/ep_cold/health", handle_health)
    rp_srv = await aiohttp_server(rp_app)

    cfg = RemoteConfig(
        runpod=RunPodConfig(
            api_key="test_key",
            endpoint_id="ep_cold",
            api_base_url=f"http://{rp_srv.host}:{rp_srv.port}/v2",
            stream_poll_interval=0.06,
            job_timeout_seconds=0.25,
            queue_timeout_seconds=5.0,
        ),
        volume=VolumeS3Config(local_volume_root=str(vol_dir)),
        server=ServerConfig(data_dir=tmp_path / "data"),
    )
    server = ComfyRemoteServer(cfg)
    client = await aiohttp_client(server.app)

    pid = str(uuid.uuid4())
    resp = await client.post(
        "/api/prompt",
        json={"prompt_id": pid, "client_id": "c_cold", "prompt": {"1": {"class_type": "SaveImage", "inputs": {}}}},
    )
    assert resp.status == 200

    for _ in range(40):
        jr = await client.get(f"/api/jobs/{pid}")
        if jr.status == 200 and (await jr.json())["status"] in ("completed", "failed"):
            break
        await asyncio.sleep(0.05)

    final_job = await (await client.get(f"/api/jobs/{pid}")).json()
    assert final_job["status"] == "completed"
    await client.close()
