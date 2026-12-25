"""Tests for worker/handler.py (`ComfyWorkerBridge`) against a simulated local ComfyUI server."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import tarfile
from pathlib import Path
from typing import Any

from aiohttp import web

from comfyui_remote.protocol import encode_binary_preview_with_metadata
from tests.conftest import make_png_bytes

# Dynamically import worker/handler.py
_HANDLER_PATH = Path(__file__).resolve().parents[1] / "worker" / "handler.py"
_SPEC = importlib.util.spec_from_file_location("worker_handler", _HANDLER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
worker_handler = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(worker_handler)


def _create_mock_comfy_server(
    volume_root: Path,
    reject_prompt: bool = False,
    hang_execution: bool = False,
) -> tuple[web.Application, dict[str, Any]]:
    state: dict[str, Any] = {
        "sockets": {},
        "history": {},
        "interrupted": [],
        "received_feature_flags": None,
    }
    app = web.Application()

    async def ws_handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        cid = request.rel_url.query.get("clientId", "default")
        state["sockets"][cid] = ws
        await ws.send_json({"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 0}}}})
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT:
                data = json.loads(msg.data)
                if data.get("type") == "feature_flags":
                    state["received_feature_flags"] = data.get("data")
                    await ws.send_json({"type": "feature_flags", "data": {"supports_preview_metadata": True}})
        state["sockets"].pop(cid, None)
        return ws

    async def post_prompt(request: web.Request) -> web.Response:
        body = await request.json()
        if reject_prompt:
            return web.json_response(
                {
                    "error": {"type": "prompt_outputs_failed_validation", "message": "Invalid ckpt"},
                    "node_errors": {"4": {"class_type": "CheckpointLoaderSimple", "errors": []}},
                },
                status=400,
            )

        pid = body["prompt_id"]
        cid = body["client_id"]

        async def _simulate_run() -> None:
            await asyncio.sleep(0.02)
            ws = state["sockets"].get(cid)
            if ws is None:
                return
            await ws.send_json({"type": "execution_start", "data": {"prompt_id": pid}})
            await ws.send_json({"type": "executing", "data": {"node": "3", "prompt_id": pid}})
            if hang_execution:
                await asyncio.sleep(10)
                return
            await ws.send_json(
                {
                    "type": "progress_state",
                    "data": {
                        "prompt_id": pid,
                        "nodes": {"3": {"value": 1, "max": 2, "state": "running", "node_id": "3"}},
                    },
                }
            )
            # Send a binary preview image with metadata
            preview_frame = encode_binary_preview_with_metadata(
                make_png_bytes(8, 8, color=(12, 34, 56, 255)),
                metadata={"node_id": "3", "prompt_id": pid},
                image_type="PNG",
            )
            await ws.send_bytes(preview_frame)

            # Write output PNG to volume
            out_dir = volume_root / "output"
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "worker_out_0001.png").write_bytes(make_png_bytes(16, 16))

            node_output = {
                "images": [{"filename": "worker_out_0001.png", "subfolder": "", "type": "output"}]
            }
            state["history"][pid] = {
                "prompt": [0, pid, body["prompt"], body.get("extra_data", {}), ["9"]],
                "outputs": {"9": node_output},
                "status": {"status_str": "success", "completed": True, "messages": []},
                "meta": {"9": {"node_id": "9"}},
            }
            await ws.send_json(
                {"type": "executed", "data": {"node": "9", "prompt_id": pid, "output": node_output}}
            )
            await ws.send_json({"type": "execution_success", "data": {"prompt_id": pid}})

        asyncio.create_task(_simulate_run())
        return web.json_response({"prompt_id": pid, "number": 0, "node_errors": {}})

    async def get_history(request: web.Request) -> web.Response:
        pid = request.match_info["prompt_id"]
        entry = state["history"].get(pid)
        return web.json_response({pid: entry} if entry else {})

    async def post_interrupt(request: web.Request) -> web.Response:
        body = await request.json()
        state["interrupted"].append(body.get("prompt_id"))
        return web.Response(status=200)

    async def _json_handler(payload: Any):
        return web.json_response(payload)

    def _make_json_route(payload: Any):
        async def _route(r: web.Request) -> web.Response:
            return web.json_response(payload)
        return _route

    async def _serve_custom_js(r: web.Request) -> web.Response:
        return web.Response(text="export const ext = true;", content_type="application/javascript")

    app.router.add_get("/ws", ws_handler)
    app.router.add_post("/prompt", post_prompt)
    app.router.add_get("/history/{prompt_id}", get_history)
    app.router.add_post("/interrupt", post_interrupt)
    app.router.add_get(
        "/system_stats",
        _make_json_route(
            {
                "system": {"comfyui_version": "0.3.99", "pytorch_version": "2.8.0+cu124"},
                "devices": [{"name": "NVIDIA RTX 4090", "type": "cuda", "index": 0, "vram_total": 24000000000}],
            }
        ),
    )
    app.router.add_get(
        "/object_info",
        _make_json_route({"CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [["a.safetensors"], {}]}}}}),
    )
    app.router.add_get("/embeddings", _make_json_route(["emb1"]))
    app.router.add_get(
        "/extensions",
        _make_json_route(["/extensions/core/builtin.js", "/extensions/custom_pack/ui.js"]),
    )
    app.router.add_get("/extensions/custom_pack/ui.js", _serve_custom_js)
    app.router.add_get("/i18n", _make_json_route({"en": {"hello": "world"}}))
    app.router.add_get("/workflow_templates", _make_json_route({"custom_pack": ["demo"]}))
    app.router.add_get("/node_replacements", _make_json_route({}))
    app.router.add_get("/global_subgraphs", _make_json_route({}))
    app.router.add_get("/models", _make_json_route(["checkpoints", "loras"]))
    return app, state


async def test_worker_execute_streams_events_and_previews(aiohttp_server, tmp_path: Path) -> None:
    vol_root = tmp_path / "runpod-volume"
    vol_root.mkdir()
    app, state = _create_mock_comfy_server(vol_root)
    srv = await aiohttp_server(app)

    bridge = worker_handler.ComfyWorkerBridge(
        comfy_url=f"http://{srv.host}:{srv.port}",
        volume_root=vol_root,
    )
    chunks = []
    async for ch in bridge.execute_prompt(
        {
            "prompt": {"9": {"class_type": "SaveImage", "inputs": {}}},
            "prompt_id": "11111111-1111-4111-8111-111111111111",
        }
    ):
        chunks.append(ch)

    assert state["received_feature_flags"]["supports_preview_metadata"] is True
    kinds = [c["kind"] for c in chunks]
    assert "accepted" in kinds
    assert "preview" in kinds
    assert "complete" in kinds

    ws_events = [c["event"] for c in chunks if c["kind"] == "ws_event"]
    assert ws_events == ["execution_start", "executing", "progress_state", "executed", "execution_success"]

    preview = next(c for c in chunks if c["kind"] == "preview")
    assert preview["image_type"] == "PNG"
    assert preview["metadata"]["node_id"] == "3"

    complete = chunks[-1]
    assert complete["success"] is True
    assert complete["outputs"]["9"]["images"][0]["filename"] == "worker_out_0001.png"


async def test_worker_validation_error_and_timeout(aiohttp_server, tmp_path: Path) -> None:
    vol_root = tmp_path / "vol"
    vol_root.mkdir()

    # 1. Validation error (HTTP 400)
    app_err, _ = _create_mock_comfy_server(vol_root, reject_prompt=True)
    srv_err = await aiohttp_server(app_err)
    bridge_err = worker_handler.ComfyWorkerBridge(f"http://{srv_err.host}:{srv_err.port}", vol_root)
    chunks = [c async for c in bridge_err.execute_prompt({"prompt": {"4": {"class_type": "CheckpointLoaderSimple"}}})]
    assert len(chunks) == 1
    assert chunks[0]["kind"] == "validation_error"
    assert "4" in chunks[0]["node_errors"]

    # 2. Timeout triggers /interrupt
    app_hang, state_hang = _create_mock_comfy_server(vol_root, hang_execution=True)
    srv_hang = await aiohttp_server(app_hang)
    bridge_hang = worker_handler.ComfyWorkerBridge(f"http://{srv_hang.host}:{srv_hang.port}", vol_root)
    pid = "22222222-2222-4222-8222-222222222222"
    hang_chunks = [
        c
        async for c in bridge_hang.execute_prompt(
            {"prompt": {"3": {"class_type": "KSampler"}}, "prompt_id": pid, "timeout": 0.15}
        )
    ]
    assert pid in state_hang["interrupted"]
    assert hang_chunks[-1]["kind"] == "complete"
    assert hang_chunks[-1]["success"] is False


async def test_worker_introspect_and_health(aiohttp_server, tmp_path: Path) -> None:
    vol_root = tmp_path / "runpod-volume"
    vol_root.mkdir()
    app, _ = _create_mock_comfy_server(vol_root)
    srv = await aiohttp_server(app)

    bridge = worker_handler.ComfyWorkerBridge(f"http://{srv.host}:{srv.port}", vol_root)
    health = await bridge.health()
    assert health["comfy_ready"] is True
    assert health["volume_mounted"] is True
    assert health["system_stats"]["devices"][0]["name"] == "NVIDIA RTX 4090"

    intro = await bridge.introspect({"write_to_volume": True})
    assert intro["kind"] == "introspect_complete"
    assert intro["manifest"]["node_count"] == 1
    assert intro["manifest"]["extension_count"] == 1

    meta_dir = vol_root / "_meta"
    assert (meta_dir / "manifest.json").is_file()
    assert (meta_dir / "object_info.json").is_file()
    assert (meta_dir / "extensions.tar.gz").is_file()

    # Confirm custom extension JS was bundled while core/ was skipped
    with tarfile.open(meta_dir / "extensions.tar.gz", mode="r:gz") as tar:
        names = tar.getnames()
        assert names == ["extensions/custom_pack/ui.js"]
