"""Tests for persisted active operations, scoped live extension logs,
restart resume, and RunPod rolling-update status tracking.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import web

from comfyui_remote.config import RemoteConfig, RunPodConfig, ServerConfig, VolumeS3Config
from comfyui_remote.image_check import GhcrImageChecker
from comfyui_remote.operations import (
    MAX_COMPLETED_OPS,
    MAX_LOG_LINES_PER_OP,
    OperationsStore,
)
from comfyui_remote.server import ComfyRemoteServer
from comfyui_remote.storage import LocalVolumeStorage
from tests.test_setup_wizard import FakeRunPodPlatform
from worker.handler import ComfyWorkerBridge, scan_installed_custom_nodes

DIGEST_V1 = "sha256:" + "a" * 64
DIGEST_V2 = "sha256:" + "b" * 64


def _make_sample_pack(root: Path, name: str, body: str = "NODE = 1\n") -> Path:
    pack = root / name
    pack.mkdir(parents=True, exist_ok=True)
    (pack / "__init__.py").write_text(body, encoding="utf-8")
    (pack / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    return pack


def test_operations_store_persistence_slicing_and_pruning(tmp_path: Path) -> None:
    ops_path = tmp_path / "active_ops.json"
    store = OperationsStore(ops_path)

    op = store.create_op("local_ext_install", pack_name="pack-a", status="running", phase="queued")
    oid = op["op_id"]
    for i in range(MAX_LOG_LINES_PER_OP + 15):
        store.append_log(oid, f"line-{i + 1}")

    # Reload from disk into a fresh OperationsStore instance
    reloaded = OperationsStore(ops_path)
    full = reloaded.get_op(oid)
    assert full is not None
    assert len(full["logs"]) == MAX_LOG_LINES_PER_OP
    assert full["log_seq"] == MAX_LOG_LINES_PER_OP + 15
    assert full["logs"][0]["line"] == "line-16"
    assert full["logs"][-1]["line"] == f"line-{MAX_LOG_LINES_PER_OP + 15}"

    # Incremental slice returns strictly entries with seq > after_seq
    tail = reloaded.get_op(oid, after_seq=MAX_LOG_LINES_PER_OP + 12)
    assert tail is not None
    assert [e["line"] for e in tail["logs"]] == [
        f"line-{MAX_LOG_LINES_PER_OP + 13}",
        f"line-{MAX_LOG_LINES_PER_OP + 14}",
        f"line-{MAX_LOG_LINES_PER_OP + 15}",
    ]

    # Pruning caps completed ops while keeping active ops intact
    for i in range(MAX_COMPLETED_OPS + 5):
        c = reloaded.create_op("local_ext_install", pack_name=f"done-{i}", status="succeeded")
        reloaded.update_op(c["op_id"], finished_at=time.time() + i)
    done_ops = [o for o in reloaded.list_ops(kind="local_ext_install") if o["status"] == "succeeded"]
    assert len(done_ops) == MAX_COMPLETED_OPS
    assert reloaded.get_op(oid) is not None  # active op was NOT pruned


async def test_scoped_log_isolation_and_async_install(
    aiohttp_server, aiohttp_client, tmp_path: Path
) -> None:
    vol_dir = tmp_path / "vol"
    (vol_dir / "_meta").mkdir(parents=True)
    ext_root = tmp_path / "local_extensions"
    _make_sample_pack(ext_root, "pack-alpha", body="ALPHA = 1\n")
    _make_sample_pack(ext_root, "pack-beta", body="BETA = 2\n")

    bridge = ComfyWorkerBridge(
        volume_root=vol_dir,
        baked_custom_nodes_dir=tmp_path / "baked_nodes",
    )
    jobs: dict[str, list[dict[str, Any]]] = {}

    async def handle_run(request: web.Request) -> web.Response:
        body = await request.json()
        inp = dict(body.get("input") or {})
        pack_id = str((inp.get("params") or {}).get("id") or "unknown")
        jid = f"rp-scoped-{len(jobs) + 1}"
        inp["skip_restart"] = True
        inp["skip_introspect"] = True
        out: list[dict[str, Any]] = [
            {"kind": "log", "line": f"[{pack_id}] step-1 installing deps"},
        ]
        async for evt in bridge.manage_nodes(inp):
            out.append(evt)
        installed = scan_installed_custom_nodes([vol_dir / "runtime" / "custom_nodes"])
        (vol_dir / "_meta" / "installed_nodes.json").write_text(
            json.dumps(installed), encoding="utf-8"
        )
        jobs[jid] = out
        return web.json_response({"id": jid, "status": "COMPLETED"})

    async def handle_stream(request: web.Request) -> web.Response:
        jid = request.match_info["job_id"]
        chunks = jobs.get(jid, [])
        return web.json_response(
            {"id": jid, "status": "COMPLETED", "stream": [{"output": c} for c in chunks]}
        )

    async def handle_status(request: web.Request) -> web.Response:
        jid = request.match_info["job_id"]
        return web.json_response({"id": jid, "status": "COMPLETED", "output": jobs.get(jid, [])})

    rp_app = web.Application()
    rp_app.router.add_post("/v2/{ep}/run", handle_run)
    rp_app.router.add_get("/v2/{ep}/stream/{job_id}", handle_stream)
    rp_app.router.add_get("/v2/{ep}/status/{job_id}", handle_status)
    rp_srv = await aiohttp_server(rp_app)
    base_url = f"http://{rp_srv.host}:{rp_srv.port}/v2"

    cfg = RemoteConfig(
        runpod=RunPodConfig(api_key="rpa_k", endpoint_id="ep_1", api_base_url=base_url),
        volume=VolumeS3Config(local_volume_root=str(vol_dir)),
        server=ServerConfig(
            data_dir=tmp_path / "data",
            auto_sync_on_startup=False,
            local_extensions_dirs=[ext_root],
        ),
    )
    proxy = ComfyRemoteServer(cfg)
    client = await aiohttp_client(proxy.app)

    # Async install returns HTTP 202 immediately with two distinct op_ids
    resp = await client.post(
        "/api/remote/local-extensions/install",
        json={"names": ["pack-alpha", "pack-beta"], "async": True},
    )
    assert resp.status == 202
    data = await resp.json()
    assert data["started"] is True
    op_ids = data["op_ids"]
    assert len(op_ids) == 2

    # Poll until both ops succeed
    alpha_id, beta_id = op_ids[0], op_ids[1]
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        pa = await (await client.get(f"/api/remote/local-extensions/progress?op_id={alpha_id}")).json()
        pb = await (await client.get(f"/api/remote/local-extensions/progress?op_id={beta_id}")).json()
        if pa["ops"][0]["status"] == "succeeded" and pb["ops"][0]["status"] == "succeeded":
            break
        await asyncio.sleep(0.05)

    pa = await (await client.get(f"/api/remote/local-extensions/progress?op_id={alpha_id}")).json()
    pb = await (await client.get(f"/api/remote/local-extensions/progress?op_id={beta_id}")).json()
    alpha_op = pa["ops"][0]
    beta_op = pb["ops"][0]
    assert alpha_op["status"] == "succeeded"
    assert beta_op["status"] == "succeeded"

    alpha_text = "\n".join(e["line"] for e in alpha_op["logs"])
    beta_text = "\n".join(e["line"] for e in beta_op["logs"])
    assert "[pack-alpha] step-1 installing deps" in alpha_text
    assert "[pack-beta]" not in alpha_text
    assert "[pack-beta] step-1 installing deps" in beta_text
    assert "[pack-alpha]" not in beta_text

    # Incremental cursor returns empty when already caught up
    tail = await (
        await client.get(
            f"/api/remote/local-extensions/progress?op_id={alpha_id}&after={alpha_op['log_seq']}"
        )
    ).json()
    assert tail["ops"][0]["logs"] == []

    await client.close()


async def test_resume_in_flight_local_ext_op_after_server_restart(
    aiohttp_server, aiohttp_client, tmp_path: Path
) -> None:
    data_dir = tmp_path / "data"
    vol_dir = tmp_path / "vol"
    (vol_dir / "_meta").mkdir(parents=True)

    # Seed persisted active_ops.json mimicking a local server crash mid-install
    seeded = OperationsStore(data_dir / "active_ops.json")
    op = seeded.create_op(
        "local_ext_install",
        pack_name="comfyui-gnm-avatar",
        pack_id="comfyui-gnm-avatar",
        rp_job_id="rp-surviving-job",
        status="running",
        phase="installing_deps",
        message="Installing Python dependencies…",
    )
    seeded.append_log(op["op_id"], "[local] Packaged 5 files into deterministic zip")

    # Also seed an op that crashed before RunPod dispatch (no rp_job_id) -> should mark failed
    orphan = seeded.create_op(
        "local_ext_install",
        pack_name="pack-orphan",
        rp_job_id=None,
        status="uploading",
        phase="uploading",
    )

    stream_chunks = [
        {"kind": "log", "line": "Installed 14 packages cleanly."},
        {"kind": "manage_complete", "success": True, "message": "Installed OK"},
    ]

    async def handle_stream(request: web.Request) -> web.Response:
        assert request.match_info["job_id"] == "rp-surviving-job"
        return web.json_response(
            {"id": "rp-surviving-job", "status": "COMPLETED", "stream": [{"output": c} for c in stream_chunks]}
        )

    async def handle_status(request: web.Request) -> web.Response:
        return web.json_response(
            {"id": "rp-surviving-job", "status": "COMPLETED", "output": stream_chunks}
        )

    rp_app = web.Application()
    rp_app.router.add_get("/v2/{ep}/stream/{job_id}", handle_stream)
    rp_app.router.add_get("/v2/{ep}/status/{job_id}", handle_status)
    rp_srv = await aiohttp_server(rp_app)
    base_url = f"http://{rp_srv.host}:{rp_srv.port}/v2"

    cfg = RemoteConfig(
        runpod=RunPodConfig(api_key="rpa_k", endpoint_id="ep_1", api_base_url=base_url),
        volume=VolumeS3Config(local_volume_root=str(vol_dir)),
        server=ServerConfig(data_dir=data_dir, auto_sync_on_startup=False),
    )
    proxy = ComfyRemoteServer(cfg)
    client = await aiohttp_client(proxy.app)

    # Wait briefly for startup resume background task to finish re-attaching
    deadline = time.monotonic() + 5.0
    resumed_op: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        res = await (
            await client.get(f"/api/remote/local-extensions/progress?op_id={op['op_id']}")
        ).json()
        resumed_op = res["ops"][0]
        if resumed_op["status"] in ("succeeded", "failed"):
            break
        await asyncio.sleep(0.05)

    assert resumed_op is not None
    assert resumed_op["status"] == "succeeded"
    lines = [e["line"] for e in resumed_op["logs"]]
    assert "[local] Packaged 5 files into deterministic zip" in lines
    assert "Installed 14 packages cleanly." in lines

    orphan_res = await (
        await client.get(f"/api/remote/local-extensions/progress?op_id={orphan['op_id']}")
    ).json()
    assert orphan_res["ops"][0]["status"] == "failed"

    await client.close()


async def test_image_rollout_tracker_and_restart_persistence(
    aiohttp_server, aiohttp_client, tmp_path: Path, monkeypatch
) -> None:
    vol_dir = tmp_path / "vol"
    vol_dir.mkdir()
    data_dir = tmp_path / "data"
    platform = FakeRunPodPlatform(vol_dir, valid_api_key="rpa_valid")
    platform.volumes.append(
        {"id": "vol-1", "name": "vol-1", "size": 50, "dataCenter": "EU-RO-1", "type": "STANDARD"}
    )
    platform.endpoints.append(
        {
            "id": "ep-roll",
            "name": "ep-roll",
            "image": f"ghcr.io/baig97/comfyui-remote-worker@{DIGEST_V1}",
            "gpu": {"pools": ["ADA_24"], "count": 1},
            "mounts": {"network": [{"volumeId": "vol-1"}]},
            "workers": {"min": 0, "max": 1, "idleTimeout": 120},
            "timeout": 1200000,
        }
    )

    worker_state: dict[str, Any] = {"workers": [], "summary": {}}

    async def handle_workers(request: web.Request) -> web.Response:
        return web.json_response(
            {"workers": worker_state["workers"], "summary": worker_state["summary"]}
        )

    async def patched_update(request: web.Request) -> web.Response:
        eid = request.match_info["endpoint_id"]
        body = await request.json()
        if "image" in body:
            for ep in platform.endpoints:
                if ep["id"] == eid:
                    ep["image"] = str(body["image"])
        return await platform.update_endpoint(request)

    rp_app = web.Application()
    rp_app.router.add_get("/v2/catalog/datacenters", platform.list_datacenters)
    rp_app.router.add_get("/v2/catalog/gpus", platform.list_gpus)
    rp_app.router.add_get("/v2/network-volumes", platform.list_volumes)
    rp_app.router.add_get("/v2/serverless", platform.list_endpoints)
    rp_app.router.add_patch("/v2/serverless/{endpoint_id}", patched_update)
    rp_app.router.add_get("/v2/serverless/{endpoint_id}/workers", handle_workers)
    rp_app.router.add_get("/v2/{endpoint_id}/health", platform.endpoint_health)
    rp_srv = await aiohttp_server(rp_app)
    rp_base = f"http://{rp_srv.host}:{rp_srv.port}/v2"

    async def ghcr_token(_: web.Request) -> web.Response:
        return web.json_response({"token": "tok"})

    async def ghcr_manifest(_: web.Request) -> web.Response:
        return web.Response(status=200, headers={"Docker-Content-Digest": DIGEST_V2})

    ghcr_app = web.Application()
    ghcr_app.router.add_get("/token", ghcr_token)
    ghcr_app.router.add_head("/v2/{owner}/{repo}/manifests/{tag}", ghcr_manifest)
    ghcr_srv = await aiohttp_server(ghcr_app)
    ghcr_base = f"http://{ghcr_srv.host}:{ghcr_srv.port}"

    class _OkS3(LocalVolumeStorage):
        def __init__(self, vc: VolumeS3Config) -> None:
            super().__init__(vol_dir)

        async def health_check(self) -> dict[str, object]:
            return {"ok": True, "backend": "mock_s3"}

    monkeypatch.setattr("comfyui_remote.server.create_storage_backend", lambda vc: _OkS3(vc))

    cfg = RemoteConfig(
        runpod=RunPodConfig(
            api_key="rpa_valid",
            endpoint_id="ep-roll",
            default_worker_image="ghcr.io/baig97/comfyui-remote-worker:latest",
            api_base_url=rp_base,
            control_api_base_url=rp_base,
            max_retries=0,
        ),
        volume=VolumeS3Config(access_key="ak", secret_key="sk", volume_id="vol-1", region="eu-ro-1"),
        server=ServerConfig(
            data_dir=data_dir,
            env_file_path=tmp_path / ".env",
            auto_sync_on_startup=False,
        ),
    )
    proxy = ComfyRemoteServer(cfg)
    proxy.setup_manager._image_checker = GhcrImageChecker(registry_base_url=ghcr_base, cache_ttl=0.0)
    client = await aiohttp_client(proxy.app)

    # Trigger rolling update V1 -> V2
    roll = await (await client.post("/api/remote/setup/endpoint/update-image", json={})).json()
    roll_op = roll["rollout"]
    assert roll_op is not None
    assert roll_op["status"] == "rolling"
    op_id = roll_op["op_id"]
    pre_iso = datetime.fromtimestamp(roll_op["started_at"] - 60, tz=timezone.utc).isoformat()
    post_iso = datetime.fromtimestamp(roll_op["started_at"] + 10, tz=timezone.utc).isoformat()

    # 1. Pre-rollout RUNNING worker -> draining_old_workers
    worker_state["workers"] = [{"id": "w-old", "status": "RUNNING", "startedAt": pre_iso}]
    worker_state["summary"] = {"running": 1, "total": 1}
    r1 = await (await client.get(f"/api/remote/setup/endpoint/rollout-status?op_id={op_id}")).json()
    assert r1["rollout"]["status"] == "rolling"
    assert r1["rollout"]["phase"] == "draining_old_workers"
    assert r1["rollout"]["pre_rollout_running"] == 1

    # 2. Restart a brand-new ComfyRemoteServer -> active_rollout is preserved in /setup/status!
    await client.close()
    proxy2 = ComfyRemoteServer(cfg)
    proxy2.setup_manager._image_checker = GhcrImageChecker(registry_base_url=ghcr_base, cache_ttl=0.0)
    client2 = await aiohttp_client(proxy2.app)

    st = await (await client2.get("/api/remote/setup/status")).json()
    assert st["active_rollout"] is not None
    assert st["active_rollout"]["op_id"] == op_id
    assert st["active_rollout"]["status"] == "rolling"

    # 3. New worker initializing -> pulling_image
    worker_state["workers"] = [{"id": "w-new", "status": "INITIALIZING", "startedAt": post_iso}]
    worker_state["summary"] = {"initializing": 1, "total": 1}
    r2 = await (await client2.get(f"/api/remote/setup/endpoint/rollout-status?op_id={op_id}")).json()
    assert r2["rollout"]["status"] == "rolling"
    assert r2["rollout"]["phase"] == "pulling_image"

    # 4. New worker throttled -> waiting_for_gpu
    worker_state["workers"] = [{"id": "w-new", "status": "THROTTLED", "startedAt": post_iso}]
    worker_state["summary"] = {"throttled": 1, "total": 1}
    r3 = await (await client2.get(f"/api/remote/setup/endpoint/rollout-status?op_id={op_id}")).json()
    assert r3["rollout"]["status"] == "rolling"
    assert r3["rollout"]["phase"] == "waiting_for_gpu"

    # 5. Settled with new worker ready -> status=settled
    worker_state["workers"] = [{"id": "w-new", "status": "IDLE", "startedAt": post_iso}]
    worker_state["summary"] = {"idle": 1, "total": 1}
    r4 = await (await client2.get(f"/api/remote/setup/endpoint/rollout-status?op_id={op_id}")).json()
    assert r4["rollout"]["status"] == "settled"
    assert r4["rollout"]["phase"] == "settled"
    assert r4["rollout"]["post_rollout_ready"] == 1

    await client2.close()
