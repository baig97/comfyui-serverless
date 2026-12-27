"""Tests for GHCR image ref parsing, manifest digest lookup, pinning on create,
and Setup Wizard rolling update detection & execution.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aiohttp import web

from comfyui_remote.config import RemoteConfig, RunPodConfig, ServerConfig, VolumeS3Config
from comfyui_remote.image_check import GhcrImageChecker, parse_ghcr_image, short_digest
from comfyui_remote.server import ComfyRemoteServer
from comfyui_remote.storage import LocalVolumeStorage
from tests.test_setup_wizard import FakeRunPodPlatform

DIGEST_V1 = "sha256:" + "1" * 64
DIGEST_V2 = "sha256:" + "2" * 64


def test_parse_ghcr_image_variants() -> None:
    p1 = parse_ghcr_image("ghcr.io/baig97/comfyui-remote-worker:latest")
    assert p1 is not None
    assert p1.repository == "baig97/comfyui-remote-worker"
    assert p1.tag == "latest"
    assert p1.pinned_digest is None
    assert p1.pinned_ref(DIGEST_V1) == f"ghcr.io/baig97/comfyui-remote-worker@{DIGEST_V1}"

    p2 = parse_ghcr_image(f"ghcr.io/baig97/comfyui-remote-worker@{DIGEST_V2}")
    assert p2 is not None
    assert p2.pinned_digest == DIGEST_V2

    assert parse_ghcr_image("docker.io/library/python:3.11") is None
    assert parse_ghcr_image("myuser/comfyui-remote-worker:latest") is None
    assert short_digest(DIGEST_V1) == "sha256:111111111111"


async def test_e2e_ghcr_detection_pinning_and_rolling_update(
    aiohttp_server, aiohttp_client, tmp_path: Path, monkeypatch
) -> None:
    vol_dir = tmp_path / "vol"
    vol_dir.mkdir()
    platform = FakeRunPodPlatform(vol_dir, valid_api_key="rpa_valid")
    platform.volumes.append(
        {"id": "vol-1", "name": "vol-1", "size": 50, "dataCenter": "EU-RO-1", "type": "STANDARD"}
    )
    # Existing legacy endpoint using mutable `:latest`
    platform.endpoints.append(
        {
            "id": "ep-legacy",
            "name": "ep-legacy",
            "image": "ghcr.io/baig97/comfyui-remote-worker:latest",
            "gpu": {"pools": ["ADA_24"], "count": 1},
            "mounts": {"network": [{"volumeId": "vol-1"}]},
            "workers": {"min": 0, "max": 1, "idleTimeout": 120},
            "timeout": 1200000,
        }
    )

    # Extend FakeRunPodPlatform PATCH handler to persist `image` changes
    orig_update = platform.update_endpoint

    async def patched_update(request: web.Request) -> web.Response:
        eid = request.match_info["endpoint_id"]
        body = await request.json()
        if "image" in body:
            for ep in platform.endpoints:
                if ep["id"] == eid:
                    ep["image"] = str(body["image"])
        return await orig_update(request)

    # Register routes with our image-updating PATCH handler
    rp_app_fixed = web.Application()
    rp_app_fixed.router.add_get("/v2/catalog/datacenters", platform.list_datacenters)
    rp_app_fixed.router.add_get("/v2/catalog/gpus", platform.list_gpus)
    rp_app_fixed.router.add_get("/v2/network-volumes", platform.list_volumes)
    rp_app_fixed.router.add_post("/v2/network-volumes", platform.create_volume)
    rp_app_fixed.router.add_get("/v2/serverless", platform.list_endpoints)
    rp_app_fixed.router.add_post("/v2/serverless", platform.create_endpoint)
    rp_app_fixed.router.add_patch("/v2/serverless/{endpoint_id}", patched_update)
    rp_app_fixed.router.add_get("/v2/{endpoint_id}/health", platform.endpoint_health)

    rp_srv = await aiohttp_server(rp_app_fixed)
    rp_base = f"http://{rp_srv.host}:{rp_srv.port}/v2"

    # Fake GHCR registry
    current_ghcr: dict[str, Any] = {"digest": DIGEST_V1, "fail": False}

    async def ghcr_token(request: web.Request) -> web.Response:
        if current_ghcr["fail"]:
            return web.Response(status=503)
        return web.json_response({"token": "tok_test"})

    async def ghcr_manifest(request: web.Request) -> web.Response:
        if current_ghcr["fail"]:
            return web.Response(status=503)
        if request.headers.get("Authorization") != "Bearer tok_test":
            return web.Response(status=401)
        return web.Response(status=200, headers={"Docker-Content-Digest": current_ghcr["digest"]})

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
            endpoint_id="ep-legacy",
            default_worker_image="ghcr.io/baig97/comfyui-remote-worker:latest",
            api_base_url=rp_base,
            control_api_base_url=rp_base,
            max_retries=0,
        ),
        volume=VolumeS3Config(access_key="ak", secret_key="sk", volume_id="vol-1", region="eu-ro-1"),
        server=ServerConfig(
            data_dir=tmp_path / "data",
            env_file_path=tmp_path / ".env",
            auto_sync_on_startup=False,
        ),
    )
    proxy = ComfyRemoteServer(cfg)
    proxy.setup_manager._image_checker = GhcrImageChecker(registry_base_url=ghcr_base, cache_ttl=0.0)
    client = await aiohttp_client(proxy.app)

    # 1. Existing mutable `:latest` endpoint is flagged as `unpinned`
    st1 = await (await client.get("/api/remote/setup/status")).json()
    assert st1["image_update"]["status"] == "unpinned"
    assert st1["image_update"]["needs_prompt"] is True
    assert st1["image_update"]["latest_digest"] == DIGEST_V1

    # 2. Rolling update pins the endpoint in place (same endpoint ID!) to DIGEST_V1
    roll1 = await (await client.post("/api/remote/setup/endpoint/update-image", json={})).json()
    assert roll1["updated"] is True
    assert roll1["endpoint_id"] == "ep-legacy"
    assert roll1["digest"] == DIGEST_V1
    assert platform.endpoints[0]["image"] == f"ghcr.io/baig97/comfyui-remote-worker@{DIGEST_V1}"
    assert roll1["image_update"]["status"] == "up_to_date"
    assert roll1["image_update"]["needs_prompt"] is False

    # 3. GitHub Actions pushes a newer `:latest` (DIGEST_V2) -> immediately detected!
    current_ghcr["digest"] = DIGEST_V2
    st2 = await (await client.get("/api/remote/setup/status?check_image=1")).json()
    assert st2["image_update"]["status"] == "update_available"
    assert st2["image_update"]["needs_prompt"] is True
    assert st2["image_update"]["deployed_digest"] == DIGEST_V1
    assert st2["image_update"]["latest_digest"] == DIGEST_V2

    # 4. Trigger rolling update to DIGEST_V2 -> endpoint rolls cleanly to new digest
    roll2 = await (await client.post("/api/remote/setup/endpoint/update-image", json={})).json()
    assert roll2["updated"] is True
    assert platform.endpoints[0]["image"] == f"ghcr.io/baig97/comfyui-remote-worker@{DIGEST_V2}"
    assert roll2["image_update"]["status"] == "up_to_date"

    # 5. GHCR unreachable -> fails open gracefully (`skipped`, never blocks setup)
    current_ghcr["fail"] = True
    st_offline = await (await client.get("/api/remote/setup/status?check_image=1")).json()
    assert st_offline["image_update"]["status"] == "skipped"
    assert st_offline["image_update"]["needs_prompt"] is False

    # 6. Creating a new endpoint with `:latest` pins the live digest automatically
    current_ghcr["fail"] = False
    st_new = await (
        await client.post(
            "/api/remote/setup/step/endpoint",
            json={
                "action": "create",
                "name": "ep-pinned",
                "image": "ghcr.io/baig97/comfyui-remote-worker:latest",
                "gpu_pools": ["ADA_24"],
            },
        )
    ).json()
    assert platform.endpoints[-1]["image"] == f"ghcr.io/baig97/comfyui-remote-worker@{DIGEST_V2}"
    assert st_new["image_update"]["status"] == "up_to_date"

    await client.close()
