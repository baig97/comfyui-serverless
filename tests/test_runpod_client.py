"""Tests for RunPodClient HTTP interactions, retries, auth errors, and cancellation."""

from __future__ import annotations

import pytest
from aiohttp import web

from comfyui_remote.config import RunPodConfig
from comfyui_remote.runpod_client import (
    RunPodAPIError,
    RunPodAuthError,
    RunPodClient,
    RunPodNotConfiguredError,
)


async def test_runpod_client_full_lifecycle_and_retries(aiohttp_server) -> None:
    attempts = {"stream": 0}
    captured_auth: list[str] = []

    async def handle_run(request: web.Request) -> web.Response:
        captured_auth.append(request.headers.get("Authorization", ""))
        body = await request.json()
        assert body["input"]["mode"] == "execute"
        return web.json_response({"id": "rp-job-1", "status": "IN_QUEUE"})

    async def handle_stream(request: web.Request) -> web.Response:
        attempts["stream"] += 1
        # Simulate transient 503 on first call to test retry backoff
        if attempts["stream"] == 1:
            return web.json_response({"error": "gateway overloaded"}, status=503)
        return web.json_response(
            {
                "status": "COMPLETED",
                "stream": [{"output": {"kind": "complete", "success": True}}],
            }
        )

    async def handle_status(request: web.Request) -> web.Response:
        return web.json_response({"id": "rp-job-1", "status": "COMPLETED", "output": []})

    async def handle_cancel(request: web.Request) -> web.Response:
        return web.json_response({"id": "rp-job-1", "status": "CANCELLED"})

    async def handle_health(request: web.Request) -> web.Response:
        return web.json_response({"workers": {"idle": 1, "running": 0}, "jobs": {"inQueue": 0}})

    app = web.Application()
    app.router.add_post("/v2/ep123/run", handle_run)
    app.router.add_get("/v2/ep123/stream/{job_id}", handle_stream)
    app.router.add_get("/v2/ep123/status/{job_id}", handle_status)
    app.router.add_post("/v2/ep123/cancel/{job_id}", handle_cancel)
    app.router.add_get("/v2/ep123/health", handle_health)

    srv = await aiohttp_server(app)
    cfg = RunPodConfig(
        api_key="rpa_secret_123",
        endpoint_id="ep123",
        api_base_url=f"http://{srv.host}:{srv.port}/v2",
        max_retries=2,
        retry_backoff_seconds=0.05,
    )
    client = RunPodClient(cfg)
    try:
        run_resp = await client.run({"mode": "execute", "prompt": {"1": {}}})
        assert run_resp["id"] == "rp-job-1"
        assert captured_auth == ["Bearer rpa_secret_123"]

        stream_resp = await client.stream("rp-job-1")
        assert stream_resp["status"] == "COMPLETED"
        assert attempts["stream"] == 2  # Retried once after 503

        st = await client.status("rp-job-1")
        assert st["status"] == "COMPLETED"

        cancel = await client.cancel("rp-job-1")
        assert cancel["status"] == "CANCELLED"

        health = await client.health()
        assert health["workers"]["idle"] == 1
    finally:
        await client.close()


async def test_runpod_client_auth_and_api_errors(aiohttp_server) -> None:
    async def _unauth(r: web.Request) -> web.Response:
        return web.json_response({"error": "bad key"}, status=401)

    async def _bad_req(r: web.Request) -> web.Response:
        return web.json_response({"error": "bad input"}, status=400)

    app = web.Application()
    app.router.add_get("/v2/ep1/health", _unauth)
    app.router.add_post("/v2/ep1/run", _bad_req)

    srv = await aiohttp_server(app)
    cfg = RunPodConfig(
        api_key="bad",
        endpoint_id="ep1",
        api_base_url=f"http://{srv.host}:{srv.port}/v2",
        max_retries=0,
    )
    client = RunPodClient(cfg)
    try:
        with pytest.raises(RunPodAuthError):
            await client.health()
        with pytest.raises(RunPodAPIError) as exc_info:
            await client.run({"mode": "execute"})
        assert exc_info.value.status_code == 400
    finally:
        await client.close()


async def test_runpod_client_unconfigured_raises() -> None:
    client = RunPodClient(RunPodConfig())
    with pytest.raises(RunPodNotConfiguredError):
        await client.health()
