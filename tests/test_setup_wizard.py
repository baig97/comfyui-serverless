"""Unit & End-to-End tests for the Setup Checklist, Dynamic RunPod Control API v2,
.env persistence, live server hot-reconfigure, and built-in setup_wizard.js extension.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from comfyui_remote.config import RemoteConfig, RunPodConfig, ServerConfig, VolumeS3Config
from comfyui_remote.runpod_client import RunPodAuthError
from comfyui_remote.runpod_control import RunPodControlClient
from comfyui_remote.server import ComfyRemoteServer
from comfyui_remote.setup_manager import persist_env_updates, remove_env_keys
from comfyui_remote.storage import LocalVolumeStorage


def test_persist_env_updates_preserves_comments_and_sets_0600(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# Keep this comment\nEXISTING_VAR=old_val\nUNTOUCHED=hello\n",
        encoding="utf-8",
    )

    persist_env_updates(
        env_file,
        {
            "EXISTING_VAR": "new_val",
            "NEW_SECRET": "rpa_secret_123",
            "SPACED_VAL": "hello world",
        },
    )

    text = env_file.read_text(encoding="utf-8")
    assert "# Keep this comment" in text
    assert "EXISTING_VAR=new_val" in text
    assert "UNTOUCHED=hello" in text
    assert "NEW_SECRET=rpa_secret_123" in text
    assert 'SPACED_VAL="hello world"' in text

    mode = stat.S_IMODE(env_file.stat().st_mode)
    assert mode == 0o600


def test_remove_env_keys_preserves_comments_and_other_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# Header\nRUNPOD_API_KEY=rpa_keep\nRUNPOD_VOLUME_ID=vol_old\n"
        "RUNPOD_VOLUME_NAME=comfyui-models\nRUNPOD_ENDPOINT_ID=ep_old\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("RUNPOD_VOLUME_ID", "vol_old")
    monkeypatch.setenv("RUNPOD_ENDPOINT_ID", "ep_old")
    monkeypatch.setenv("RUNPOD_VOLUME_NAME", "comfyui-models")

    remove_env_keys(env_file, ("RUNPOD_VOLUME_ID", "RUNPOD_ENDPOINT_ID"))

    text = env_file.read_text(encoding="utf-8")
    assert "# Header" in text
    assert "RUNPOD_API_KEY=rpa_keep" in text
    assert "RUNPOD_VOLUME_NAME=comfyui-models" in text
    assert "RUNPOD_VOLUME_ID=" not in text
    assert "RUNPOD_ENDPOINT_ID=" not in text
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


class FakeRunPodPlatform:
    """Simulates BOTH RunPod Management REST API v2 and Inference Serverless API v2."""

    def __init__(self, volume_root: Path, valid_api_key: str = "rpa_valid_key_9876") -> None:
        self.volume_root = volume_root
        self.valid_api_key = valid_api_key
        self.volumes: list[dict[str, Any]] = [
            {
                "id": "vol-other-1",
                "name": "unrelated-volume",
                "size": 20,
                "dataCenter": "US-IL-1",
                "type": "STANDARD",
            }
        ]
        self.endpoints: list[dict[str, Any]] = []
        self.datacenters: list[dict[str, Any]] = [
            {
                "id": "EU-RO-1",
                "name": "EU-RO-1",
                "region": "EUROPE",
                "globalNetwork": True,
                "networkVolumeTypes": ["STANDARD", "HIGH_PERFORMANCE"],
                "networkVolumePrice": {"standardPerGbMonth": 0.09},
                "gpuAvailability": [
                    {"id": "NVIDIA GeForce RTX 4090", "name": "RTX 4090", "availability": "HIGH"},
                    {"id": "NVIDIA L4", "name": "L4", "availability": "LOW"},
                ],
            },
            {
                "id": "US-IL-1",
                "name": "US-IL-1",
                "region": "NORTH_AMERICA",
                "globalNetwork": False,
                "networkVolumeTypes": ["STANDARD"],
                "networkVolumePrice": {"standardPerGbMonth": 0.07},
                "gpuAvailability": [
                    {"id": "NVIDIA A100 80GB PCIe", "name": "A100 PCIe", "availability": "MEDIUM"},
                ],
            },
        ]
        self.gpus: list[dict[str, Any]] = [
            # Non-serverless entries that MUST be filtered out of Serverless GPU pools
            {
                "id": "unknown",
                "name": "unknown",
                "pool": None,
                "memory": 0,
                "availability": "NONE",
                "price": {"community": 0, "secure": 0},
            },
            {
                "id": "NVIDIA GeForce RTX 3070",
                "name": "RTX 3070",
                "pool": None,
                "memory": 8,
                "availability": "NONE",
                "price": {"community": 0.13, "secure": 0},
            },
            # Serverless pool ADA_24 (HIGH in EU-RO-1)
            {
                "id": "NVIDIA GeForce RTX 4090",
                "name": "RTX 4090",
                "pool": "ADA_24",
                "memory": 24,
                "availability": "HIGH",
                "price": {"serverless": 1.34, "secure": 0.89},
                "dataCenters": [
                    {"id": "EU-RO-1", "name": "EU-RO-1", "availability": "HIGH"},
                    {"id": "US-IL-1", "name": "US-IL-1", "availability": "MEDIUM"},
                ],
            },
            # Serverless pool AMPERE_24 with 2 GPUs (only L4 stocked in EU-RO-1)
            {
                "id": "NVIDIA L4",
                "name": "L4",
                "pool": "AMPERE_24",
                "memory": 24,
                "availability": "LOW",
                "price": {"serverless": 0.75, "secure": 0.44},
                "dataCenters": [
                    {"id": "EU-RO-1", "name": "EU-RO-1", "availability": "LOW"},
                ],
            },
            {
                "id": "NVIDIA GeForce RTX 3090",
                "name": "RTX 3090",
                "pool": "AMPERE_24",
                "memory": 24,
                "availability": "LOW",
                "price": {"serverless": 0.75, "secure": 0.46},
                "dataCenters": [
                    {"id": "US-IL-1", "name": "US-IL-1", "availability": "LOW"},
                ],
            },
            # Serverless pool AMPERE_80 (NOT in EU-RO-1)
            {
                "id": "NVIDIA A100 80GB PCIe",
                "name": "A100 PCIe",
                "pool": "AMPERE_80",
                "memory": 80,
                "availability": "MEDIUM",
                "price": {"serverless": 2.99, "secure": 2.09},
                "dataCenters": [
                    {"id": "US-IL-1", "name": "US-IL-1", "availability": "MEDIUM"},
                ],
            },
        ]

    def _check_auth(self, request: web.Request) -> web.Response | None:
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {self.valid_api_key}":
            return web.json_response({"detail": "Invalid API key"}, status=401)
        return None

    def create_app(self) -> web.Application:
        app = web.Application()
        # Management REST API v2 routes
        app.router.add_get("/v2/catalog/datacenters", self.list_datacenters)
        app.router.add_get("/v2/catalog/gpus", self.list_gpus)
        app.router.add_get("/v2/network-volumes", self.list_volumes)
        app.router.add_post("/v2/network-volumes", self.create_volume)
        app.router.add_get("/v2/serverless", self.list_endpoints)
        app.router.add_post("/v2/serverless", self.create_endpoint)
        app.router.add_patch("/v2/serverless/{endpoint_id}", self.update_endpoint)
        app.router.add_get("/v2/serverless/{endpoint_id}/workers", self.endpoint_workers)
        # Inference Serverless API v2 routes
        app.router.add_get("/v2/{endpoint_id}/health", self.endpoint_health)
        app.router.add_post("/v2/{endpoint_id}/run", self.endpoint_run)
        app.router.add_get("/v2/{endpoint_id}/status/{job_id}", self.endpoint_status)
        app.router.add_post("/v2/{endpoint_id}/purge-queue", self.endpoint_purge_queue)
        app.router.add_post("/v2/{endpoint_id}/runsync", self.endpoint_runsync)
        return app

    async def list_datacenters(self, request: web.Request) -> web.Response:
        err = self._check_auth(request)
        if err:
            return err
        return web.json_response({"datacenters": self.datacenters})

    async def list_gpus(self, request: web.Request) -> web.Response:
        err = self._check_auth(request)
        if err:
            return err
        # Mirror RunPod API v2 requirement: include=AVAILABILITY requires product=SERVERLESS
        if request.rel_url.query.get("include") == "AVAILABILITY" and not request.rel_url.query.get("product"):
            return web.json_response({"detail": "product is required with include=AVAILABILITY"}, status=400)
        return web.json_response({"gpus": self.gpus})

    async def list_volumes(self, request: web.Request) -> web.Response:
        err = self._check_auth(request)
        if err:
            return err
        return web.json_response({"networkVolumes": self.volumes})

    async def create_volume(self, request: web.Request) -> web.Response:
        err = self._check_auth(request)
        if err:
            return err
        body = await request.json()
        new_vol = {
            "id": f"vol-created-{len(self.volumes) + 1}",
            "name": body["name"],
            "size": int(body["size"]),
            "dataCenter": body["dataCenter"],
            "type": body.get("type", "STANDARD"),
        }
        self.volumes.append(new_vol)
        return web.json_response(new_vol, status=201)

    async def list_endpoints(self, request: web.Request) -> web.Response:
        err = self._check_auth(request)
        if err:
            return err
        return web.json_response({"endpoints": self.endpoints})

    async def create_endpoint(self, request: web.Request) -> web.Response:
        err = self._check_auth(request)
        if err:
            return err
        body = await request.json()
        # Enforce exact RunPod OpenAPI v2 CreateEndpointRequest rules
        if "scaling" not in body or "executionTimeout" in body or "networkVolumeId" in body:
            return web.json_response({"detail": "Request validation failed."}, status=422)
        if body.get("name") in getattr(self, "reserved_template_names", set()):
            return web.json_response(
                {
                    "detail": (
                        "endpoint template names must be unique. "
                        "check that you do not already have an endpoint with a similar template."
                    )
                },
                status=400,
            )
        assert isinstance(body.get("timeout"), int) and body["timeout"] >= 1000
        assert body.get("flashboot") in (None, "OFF", "FLASHBOOT", "PRIORITY_FLASHBOOT")
        mounts = body.get("mounts") or {}
        new_ep = {
            "id": f"ep-created-{len(self.endpoints) + 1}",
            "name": body["name"],
            "image": body["image"],
            "type": body["type"],
            "scaling": body["scaling"],
            "gpu": body["gpu"],
            "workers": body["workers"],
            "timeout": body["timeout"],
            "flashboot": body.get("flashboot", "OFF"),
            "mounts": mounts,
            "dataCenterIds": body.get("dataCenterIds", []),
        }
        self.endpoints.append(new_ep)
        return web.json_response(new_ep, status=201)

    async def update_endpoint(self, request: web.Request) -> web.Response:
        err = self._check_auth(request)
        if err:
            return err
        eid = request.match_info["endpoint_id"]
        body = await request.json()
        for ep in self.endpoints:
            if ep["id"] == eid:
                if "name" in body:
                    ep["name"] = body["name"]
                if "timeout" in body:
                    ep["timeout"] = int(body["timeout"])
                if isinstance(body.get("workers"), dict):
                    ep.setdefault("workers", {}).update(body["workers"])
                if isinstance(body.get("gpu"), dict):
                    ep["gpu"] = body["gpu"]
                return web.json_response(ep, status=200)
        return web.json_response({"error": "Not found"}, status=404)

    async def endpoint_workers(self, request: web.Request) -> web.Response:
        err = self._check_auth(request)
        if err:
            return err
        return web.json_response(
            {
                "summary": {
                    "idle": 0,
                    "initializing": 1,
                    "running": 0,
                    "throttled": 0,
                    "unhealthy": 0,
                    "total": 1,
                },
                "workers": [
                    {
                        "id": "w-1",
                        "status": "INITIALIZING",
                        "gpuTypeId": "NVIDIA GeForce RTX 4090",
                        "dataCenterId": "EU-RO-1",
                    }
                ],
            }
        )

    async def endpoint_health(self, request: web.Request) -> web.Response:
        err = self._check_auth(request)
        if err:
            return err
        ep_id = request.match_info["endpoint_id"]
        if not any(ep["id"] == ep_id for ep in self.endpoints):
            return web.json_response({"error": "Endpoint not found"}, status=404)
        return web.json_response({"workers": {"idle": 0, "running": 0}, "jobs": {"inQueue": 0}})

    def _seed_introspect_meta(self) -> dict[str, Any]:
        meta_dir = self.volume_root / "_meta"
        meta_dir.mkdir(parents=True, exist_ok=True)
        manifest = {"schema_version": 2, "node_count": 1, "installed_pack_count": 0}
        (meta_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (meta_dir / "object_info.json").write_text(
            json.dumps({"SaveImage": {"input": {"required": {}}, "output": [], "output_node": True}}),
            encoding="utf-8",
        )
        return manifest

    async def endpoint_run(self, request: web.Request) -> web.Response:
        err = self._check_auth(request)
        if err:
            return err
        body = await request.json()
        if (body.get("input") or {}).get("mode") == "introspect":
            manifest = self._seed_introspect_meta()
            return web.json_response({"id": "rp-intro-1", "status": "COMPLETED", "output": [manifest]})
        return web.json_response({"id": "rp-1", "status": "COMPLETED", "output": {}})

    async def endpoint_status(self, request: web.Request) -> web.Response:
        err = self._check_auth(request)
        if err:
            return err
        return web.json_response({"id": request.match_info["job_id"], "status": "COMPLETED", "output": []})

    async def endpoint_purge_queue(self, request: web.Request) -> web.Response:
        err = self._check_auth(request)
        if err:
            return err
        return web.json_response({"removed": 1, "status": "completed"})

    async def endpoint_runsync(self, request: web.Request) -> web.Response:
        err = self._check_auth(request)
        if err:
            return err
        body = await request.json()
        if (body.get("input") or {}).get("mode") == "introspect":
            manifest = self._seed_introspect_meta()
            return web.json_response({"id": "rp-intro-1", "status": "COMPLETED", "output": [manifest]})
        return web.json_response({"id": "rp-1", "status": "COMPLETED", "output": {}})


async def test_runpod_control_client_catalog_and_auth(aiohttp_server, tmp_path: Path) -> None:
    platform = FakeRunPodPlatform(tmp_path / "vol")
    srv = await aiohttp_server(platform.create_app())
    base = f"http://{srv.host}:{srv.port}/v2"

    ctrl = RunPodControlClient(
        RunPodConfig(api_key=platform.valid_api_key, control_api_base_url=base, max_retries=0)
    )
    try:
        with pytest.raises(RunPodAuthError):
            await ctrl.validate_api_key("wrong_key")

        v_res = await ctrl.validate_api_key(platform.valid_api_key)
        assert v_res["valid"] is True

        dcs = await ctrl.list_datacenters()
        assert [d["id"] for d in dcs] == ["EU-RO-1", "US-IL-1"]
        assert dcs[0]["network_volume_types"] == ["STANDARD", "HIGH_PERFORMANCE"]

        gpus = await ctrl.list_gpus()
        eligible_pools = sorted({g["pool"] for g in gpus if g["serverless_eligible"]})
        assert eligible_pools == ["ADA_24", "AMPERE_24", "AMPERE_80"]
        assert all(g["id"] not in ("unknown", "NVIDIA GeForce RTX 3070") for g in gpus if g["serverless_eligible"])

        created_vol = await ctrl.create_network_volume(
            name="comfy-weights", size=100, data_center="EU-RO-1", volume_type="HIGH_PERFORMANCE"
        )
        assert created_vol["name"] == "comfy-weights"
        assert created_vol["data_center"] == "EU-RO-1"

        # Verify automatic recovery when RunPod rejects a recently-deleted template name
        platform.reserved_template_names = {"comfyui-remote-worker"}
        ep = await ctrl.create_endpoint(
            name="comfyui-remote-worker",
            image="myuser/comfyui-remote-worker:latest",
            gpu_pools=["ADA_24"],
        )
        assert ep["id"]
        assert ep["name"] == "comfyui-remote-worker"
    finally:
        await ctrl.close()


async def test_e2e_five_step_setup_wizard_and_hot_reconfigure(
    aiohttp_server, aiohttp_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ensure test never mutates user's real env vars
    for k in (
        "RUNPOD_API_KEY",
        "RUNPOD_ENDPOINT_ID",
        "RUNPOD_S3_ACCESS_KEY",
        "RUNPOD_S3_SECRET_KEY",
        "RUNPOD_VOLUME_ID",
        "RUNPOD_VOLUME_NAME",
        "RUNPOD_VOLUME_REGION",
        "RUNPOD_WORKER_IMAGE",
    ):
        monkeypatch.delenv(k, raising=False)

    vol_dir = tmp_path / "mock_s3_volume"
    vol_dir.mkdir()
    env_file = tmp_path / ".env"

    platform = FakeRunPodPlatform(vol_dir, valid_api_key="rpa_live_secret_9999")
    rp_srv = await aiohttp_server(platform.create_app())
    base_url = f"http://{rp_srv.host}:{rp_srv.port}/v2"

    # Mock S3 storage backend that validates credentials and backs onto `vol_dir`
    valid_s3_access = "user_s3_ok"
    valid_s3_secret = "rps_s3_super_secret"

    class _MockS3Backend(LocalVolumeStorage):
        def __init__(self, vol_cfg: VolumeS3Config) -> None:
            super().__init__(vol_dir)
            self._vol_cfg = vol_cfg

        async def health_check(self) -> dict[str, object]:
            ok = (
                self._vol_cfg.access_key == valid_s3_access
                and self._vol_cfg.secret_key == valid_s3_secret
                and bool(self._vol_cfg.volume_id)
            )
            return (
                {"ok": True, "backend": "mock_s3", "volume_id": self._vol_cfg.volume_id}
                if ok
                else {"ok": False, "backend": "mock_s3", "error": "SignatureDoesNotMatch"}
            )

    monkeypatch.setattr("comfyui_remote.server.create_storage_backend", lambda vc: _MockS3Backend(vc))

    # Start server unconfigured, EXCEPT user asked for a volume named "comfyui-models"
    cfg = RemoteConfig(
        runpod=RunPodConfig(
            api_key="",
            endpoint_id="",
            api_base_url=base_url,
            control_api_base_url=base_url,
            max_retries=0,
        ),
        volume=VolumeS3Config(volume_name="comfyui-models"),
        server=ServerConfig(
            data_dir=tmp_path / "proxy_data",
            env_file_path=env_file,
            auto_sync_on_startup=False,
        ),
    )
    proxy = ComfyRemoteServer(cfg)
    proxy.setup_manager._storage_probe_factory = lambda vc: _MockS3Backend(vc)
    client = await aiohttp_client(proxy.app)

    # 0. Built-in setup_wizard.js extension is listed and served cleanly
    ext_list = await (await client.get("/extensions")).json()
    assert "/extensions/comfyui_remote/setup_wizard.js" in ext_list
    ext_js = await client.get("/extensions/comfyui_remote/setup_wizard.js")
    assert ext_js.status == 200
    assert "comfyui_remote.setup" in await ext_js.text()

    # Initial status: Level 1 missing, Levels 2-5 blocked
    st0 = await (await client.get("/api/remote/setup/status")).json()
    assert st0["ready"] is False
    assert st0["current_step"] == "runpod_api_key"
    assert [s["status"] for s in st0["steps"]] == ["missing", "blocked", "blocked", "blocked", "blocked"]

    # --- STEP 1: API Key (bad rejected, valid persists & advances to Step 2) ---
    bad_key_r = await client.post("/api/remote/setup/step/api_key", json={"api_key": "bad_key"})
    assert bad_key_r.status == 401

    st1 = await (
        await client.post("/api/remote/setup/step/api_key", json={"api_key": platform.valid_api_key})
    ).json()
    assert st1["ready"] is False
    assert st1["current_step"] == "network_volume"
    vol_step = next(s for s in st1["steps"] if s["id"] == "network_volume")
    assert vol_step["status"] == "missing"
    assert "comfyui-models" in vol_step["message"]
    assert "does not exist" in vol_step["message"]

    # --- STEP 2: Dynamic Volume Options + Create Volume ---
    vol_opts = await (await client.get("/api/remote/setup/options/volumes")).json()
    assert [d["id"] for d in vol_opts["datacenters"]] == ["EU-RO-1", "US-IL-1"]
    assert vol_opts["default_data_center"] == "EU-RO-1"
    assert vol_opts["datacenters"][0]["network_volume_types"] == ["STANDARD", "HIGH_PERFORMANCE"]
    assert len(vol_opts["existing_volumes"]) == 1

    st2 = await (
        await client.post(
            "/api/remote/setup/step/volume",
            json={
                "action": "create",
                "name": "comfyui-models",
                "size": 80,
                "data_center": "EU-RO-1",
                "type": "HIGH_PERFORMANCE",
            },
        )
    ).json()
    assert st2["volume"]["name"] == "comfyui-models"
    assert st2["current_step"] == "s3_credentials"
    created_vol_id = st2["volume"]["id"]
    assert st2["config"]["volume_id"] == created_vol_id
    assert st2["config"]["volume_region"] == "eu-ro-1"

    # --- STEP 3: S3 Credentials (bad rejected, valid verified & advances to Step 4) ---
    bad_s3 = await client.post(
        "/api/remote/setup/step/s3_keys",
        json={"access_key": "wrong", "secret_key": "wrong"},
    )
    assert bad_s3.status == 400

    st3 = await (
        await client.post(
            "/api/remote/setup/step/s3_keys",
            json={"access_key": valid_s3_access, "secret_key": valid_s3_secret},
        )
    ).json()
    assert st3["current_step"] == "serverless_endpoint"

    # --- STEP 4: Dynamic Serverless GPU Pools (filtered by EU-RO-1, hourly + per-sec pricing) ---
    ep_opts = await (await client.get("/api/remote/setup/options/endpoints")).json()
    # Sensible defaults replicate the public worker image + multi-pool failover set
    assert ep_opts["default_worker_image"] == "ghcr.io/baig97/comfyui-remote-worker:latest"
    assert ep_opts["defaults"]["gpu_pools"] == ["ADA_24", "AMPERE_24"]
    # Non-serverless entries (unknown, RTX 3070) must be excluded
    assert all(g["id"] not in ("unknown", "NVIDIA GeForce RTX 3070") for g in ep_opts["gpus"])
    pool_map = {p["pool"]: p for p in ep_opts["gpu_pools"]}
    assert set(pool_map.keys()) == {"ADA_24", "AMPERE_24", "AMPERE_80"}

    # ADA_24 is HIGH in EU-RO-1 with accurate hourly + per-second pricing
    assert pool_map["ADA_24"]["available_in_volume_dc"] is True
    assert pool_map["ADA_24"]["volume_dc_availability"] == "HIGH"
    assert pool_map["ADA_24"]["price_per_hr"] == 1.34
    assert abs(pool_map["ADA_24"]["price_per_sec"] - (1.34 / 3600.0)) < 1e-5

    # AMPERE_24 deduplicates L4 + RTX 3090 and lists ONLY L4 as compatible in EU-RO-1
    assert pool_map["AMPERE_24"]["available_in_volume_dc"] is True
    assert [g["name"] for g in pool_map["AMPERE_24"]["compatible_gpus"]] == ["L4"]
    assert pool_map["AMPERE_24"]["volume_dc_availability"] == "LOW"

    # AMPERE_80 is only in US-IL-1 -> unavailable in EU-RO-1
    assert pool_map["AMPERE_80"]["available_in_volume_dc"] is False
    assert pool_map["AMPERE_80"]["volume_dc_availability"] == "NONE"

    st4 = await (
        await client.post(
            "/api/remote/setup/step/endpoint",
            json={
                "action": "create",
                "name": "comfyui-prod",
                "image": "myuser/comfyui-remote-worker:latest",
                "gpu_pools": ["ADA_24", "AMPERE_24"],
                "min_workers": 0,
                "max_workers": 2,
                "idle_timeout": 120,
            },
        )
    ).json()
    assert st4["endpoint"]["network_volume_id"] == created_vol_id
    assert st4["endpoint"]["gpu_pools"] == ["ADA_24", "AMPERE_24"]
    assert platform.endpoints[-1]["flashboot"] == "FLASHBOOT"
    assert st4["current_step"] == "metadata_sync"

    # Step 5 progress & purge endpoints work cleanly
    prog_idle = await (await client.get("/api/remote/setup/step/introspect/progress")).json()
    assert prog_idle["active"] is False
    purge_res = await (await client.post("/api/remote/setup/step/introspect/purge")).json()
    assert purge_res["purged"] is True

    # --- STEP 5: Initial Introspection -> READY! ---
    st5 = await (
        await client.post("/api/remote/setup/step/introspect", json={"action": "introspect"})
    ).json()
    assert st5["ready"] is True
    assert st5["current_step"] is None
    assert st5["completed_count"] == 5
    assert all(s["status"] == "ok" for s in st5["steps"])
    prog_done = await (await client.get("/api/remote/setup/step/introspect/progress")).json()
    assert prog_done["phase"] == "completed"
    assert prog_done["percent"] == 100

    # Security check: raw secrets NEVER appear in GET /api/remote/setup/status
    final_raw = await (await client.get("/api/remote/setup/status")).text()
    assert platform.valid_api_key not in final_raw
    assert valid_s3_secret not in final_raw

    # Persistence check: .env has all saved values with 0600 permissions
    env_text = env_file.read_text(encoding="utf-8")
    assert f"RUNPOD_API_KEY={platform.valid_api_key}" in env_text
    assert f"RUNPOD_VOLUME_ID={created_vol_id}" in env_text
    assert "RUNPOD_VOLUME_NAME=comfyui-models" in env_text
    assert f"RUNPOD_S3_SECRET_KEY={valid_s3_secret}" in env_text
    assert f"RUNPOD_ENDPOINT_ID={st4['endpoint']['id']}" in env_text
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    # Live timer & multi-GPU pool updates via PATCH /api/remote/setup/endpoint/settings
    bad_timers = await client.patch(
        "/api/remote/setup/endpoint/settings",
        json={"idle_timeout": 99999},
    )
    assert bad_timers.status == 400

    bad_pools = await client.patch(
        "/api/remote/setup/endpoint/settings",
        json={"gpu_pools": []},
    )
    assert bad_pools.status == 400

    upd_resp = await client.patch(
        "/api/remote/setup/endpoint/settings",
        json={"idle_timeout": 300, "execution_timeout": 1800, "gpu_pools": ["ADA_24", "AMPERE_24"]},
    )
    assert upd_resp.status == 200
    upd = await upd_resp.json()
    assert upd["config"]["job_timeout_seconds"] == 1800
    ep_step_after = next(s for s in upd["steps"] if s["id"] == "serverless_endpoint")
    assert ep_step_after["details"]["endpoint"]["idle_timeout"] == 300
    assert ep_step_after["details"]["endpoint"]["execution_timeout"] == 1800
    assert ep_step_after["details"]["endpoint"]["gpu_pools"] == ["ADA_24", "AMPERE_24"]
    assert "COMFY_REMOTE_JOB_TIMEOUT_SECONDS=1800" in env_file.read_text(encoding="utf-8")

    # Deletion detection: even if RunPod's inference `/health` still returns 200
    # briefly after an endpoint is deleted, removing it from Control API list
    # must immediately re-open Step 4 (`serverless_endpoint` -> `missing`).
    platform.endpoints.clear()
    after_del = await (await client.get("/api/remote/setup/status")).json()
    assert after_del["ready"] is False
    assert after_del["current_step"] == "serverless_endpoint"
    ep_step = next(s for s in after_del["steps"] if s["id"] == "serverless_endpoint")
    assert ep_step["status"] == "missing"

    await client.close()


async def test_drift_detection_selective_reset_and_fresh_recovery(
    aiohttp_server, aiohttp_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for k in (
        "RUNPOD_API_KEY",
        "RUNPOD_ENDPOINT_ID",
        "RUNPOD_S3_ACCESS_KEY",
        "RUNPOD_S3_SECRET_KEY",
        "RUNPOD_VOLUME_ID",
        "RUNPOD_VOLUME_NAME",
        "RUNPOD_VOLUME_REGION",
        "RUNPOD_WORKER_IMAGE",
    ):
        monkeypatch.delenv(k, raising=False)

    vol_dir = tmp_path / "mock_s3_volume"
    vol_dir.mkdir()
    data_dir = tmp_path / "proxy_data"
    env_file = tmp_path / ".env"

    env_file.write_text(
        "RUNPOD_API_KEY=rpa_live_secret_9999\n"
        "RUNPOD_S3_ACCESS_KEY=user_s3_ok\n"
        "RUNPOD_S3_SECRET_KEY=rps_s3_super_secret\n"
        "RUNPOD_VOLUME_ID=vol_deleted_123\n"
        "RUNPOD_VOLUME_NAME=my-comfy-vol\n"
        "RUNPOD_VOLUME_REGION=eu-ro-1\n"
        "RUNPOD_ENDPOINT_ID=ep_deleted_456\n"
        "RUNPOD_WORKER_IMAGE=ghcr.io/baig97/comfyui-remote-worker:latest\n",
        encoding="utf-8",
    )

    # Seed stale local `_meta/` cache tied to the deleted volume/endpoint + a user workflow
    meta_dir = data_dir / "meta"
    meta_dir.mkdir(parents=True)
    (meta_dir / "object_info.json").write_text(
        json.dumps({"SaveImage": {"input": {"required": {}}, "output": [], "output_node": True}}),
        encoding="utf-8",
    )
    (meta_dir / "manifest.json").write_text(
        json.dumps({"node_count": 1173}), encoding="utf-8"
    )
    (meta_dir / "source_binding.json").write_text(
        json.dumps({"volume_id": "vol_deleted_123", "endpoint_id": "ep_deleted_456"}),
        encoding="utf-8",
    )
    wf_file = data_dir / "user" / "default" / "workflows" / "keep_me.json"
    wf_file.parent.mkdir(parents=True)
    wf_file.write_text('{"saved": true}', encoding="utf-8")

    platform = FakeRunPodPlatform(vol_dir, valid_api_key="rpa_live_secret_9999")
    rp_srv = await aiohttp_server(platform.create_app())
    base_url = f"http://{rp_srv.host}:{rp_srv.port}/v2"

    s3_sync_calls = 0

    class _TrackingMockS3(LocalVolumeStorage):
        def __init__(self, vol_cfg: VolumeS3Config) -> None:
            super().__init__(vol_dir)
            self._vol_cfg = vol_cfg

        async def get_bytes(self, key: str) -> bytes:
            nonlocal s3_sync_calls
            s3_sync_calls += 1
            return await super().get_bytes(key)

        async def health_check(self) -> dict[str, object]:
            ok = (
                self._vol_cfg.access_key == "user_s3_ok"
                and self._vol_cfg.secret_key == "rps_s3_super_secret"
                and bool(self._vol_cfg.volume_id)
            )
            return {"ok": ok, "backend": "mock_s3", "volume_id": self._vol_cfg.volume_id}

    monkeypatch.setattr("comfyui_remote.server.create_storage_backend", lambda vc: _TrackingMockS3(vc))

    cfg = RemoteConfig(
        runpod=RunPodConfig(
            api_key="rpa_live_secret_9999",
            endpoint_id="ep_deleted_456",
            default_worker_image="ghcr.io/baig97/comfyui-remote-worker:latest",
            api_base_url=base_url,
            control_api_base_url=base_url,
            max_retries=0,
        ),
        volume=VolumeS3Config(
            access_key="user_s3_ok",
            secret_key="rps_s3_super_secret",
            volume_id="vol_deleted_123",
            volume_name="my-comfy-vol",
            region="eu-ro-1",
        ),
        server=ServerConfig(
            data_dir=data_dir,
            env_file_path=env_file,
            auto_sync_on_startup=True,
        ),
    )
    proxy = ComfyRemoteServer(cfg)
    client = await aiohttp_client(proxy.app)

    # 1. Startup skipped hammering S3 against the deleted volume!
    assert s3_sync_calls == 0

    # 2. Status detects volume_missing, endpoint_missing, and meta_cache_stale
    st = await (await client.get("/api/remote/setup/status")).json()
    assert st["ready"] is False
    assert st["current_step"] == "network_volume"
    drift = st["drift"]
    assert drift["detected"] is True
    assert {item["kind"] for item in drift["items"]} == {
        "volume_missing",
        "endpoint_missing",
        "meta_cache_stale",
    }
    assert drift["flags"] == {
        "clear_volume": True,
        "clear_endpoint": True,
        "clear_meta_cache": True,
    }

    # 3. Selective reset removes ONLY stale IDs + `_meta/` cache, keeps secrets & pre-fill hints!
    reset = await (await client.post("/api/remote/setup/reset-deployment", json={})).json()
    assert reset["cleared"] == {
        "volume_id": True,
        "endpoint_id": True,
        "meta_cache": True,
    }
    assert reset["drift"]["detected"] is False
    assert reset["current_step"] == "network_volume"

    env_after = env_file.read_text(encoding="utf-8")
    assert "RUNPOD_API_KEY=rpa_live_secret_9999" in env_after
    assert "RUNPOD_S3_ACCESS_KEY=user_s3_ok" in env_after
    assert "RUNPOD_S3_SECRET_KEY=rps_s3_super_secret" in env_after
    assert "RUNPOD_VOLUME_NAME=my-comfy-vol" in env_after
    assert "RUNPOD_VOLUME_REGION=eu-ro-1" in env_after
    assert "RUNPOD_WORKER_IMAGE=ghcr.io/baig97/comfyui-remote-worker:latest" in env_after
    assert "RUNPOD_VOLUME_ID=" not in env_after
    assert "RUNPOD_ENDPOINT_ID=" not in env_after
    assert not (meta_dir / "object_info.json").exists()
    assert wf_file.read_text(encoding="utf-8") == '{"saved": true}'

    # 4. Pre-fill name still suggested in Step 2!
    vol_opts = await (await client.get("/api/remote/setup/options/volumes")).json()
    assert vol_opts["suggested_name"] == "my-comfy-vol"
    assert vol_opts["default_data_center"] == "EU-RO-1"

    # 5. Creating a new volume auto-passes Step 3 using the preserved S3 keys!
    st_vol = await (
        await client.post(
            "/api/remote/setup/step/volume",
            json={"action": "create", "name": "my-comfy-vol", "size": 50, "data_center": "EU-RO-1"},
        )
    ).json()
    step_map = {s["id"]: s for s in st_vol["steps"]}
    assert step_map["network_volume"]["status"] == "ok"
    assert step_map["s3_credentials"]["status"] == "ok"
    assert st_vol["current_step"] == "serverless_endpoint"

    # 6. Creating a new endpoint leaves Step 5 properly `missing` (not falsely green!)
    st_ep = await (
        await client.post(
            "/api/remote/setup/step/endpoint",
            json={
                "action": "create",
                "name": "comfyui-fresh",
                "image": "ghcr.io/baig97/comfyui-remote-worker:latest",
                "gpu_pools": ["ADA_24"],
            },
        )
    ).json()
    assert st_ep["ready"] is False
    assert st_ep["current_step"] == "metadata_sync"
    ep_steps = {s["id"]: s for s in st_ep["steps"]}
    assert ep_steps["metadata_sync"]["status"] == "missing"

    await client.close()


async def test_drift_volume_endpoint_mismatch_and_offline_safety(
    aiohttp_server, aiohttp_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vol_dir = tmp_path / "vol"
    vol_dir.mkdir()
    platform = FakeRunPodPlatform(vol_dir, valid_api_key="rpa_valid")
    # Volume A exists, Endpoint mounts Volume B ("vol-other-1") -> mismatch!
    platform.volumes.append(
        {"id": "vol-a", "name": "vol-a", "size": 50, "dataCenter": "EU-RO-1", "type": "STANDARD"}
    )
    platform.endpoints.append(
        {
            "id": "ep-mismatch",
            "name": "ep-mismatch",
            "image": "img:latest",
            "gpu": {"pools": ["ADA_24"], "count": 1},
            "mounts": {"network": [{"volumeId": "vol-other-1"}]},
            "workers": {"min": 0, "max": 1, "idleTimeout": 120},
            "timeout": 1200000,
        }
    )
    rp_srv = await aiohttp_server(platform.create_app())
    base_url = f"http://{rp_srv.host}:{rp_srv.port}/v2"

    class _OkS3(LocalVolumeStorage):
        def __init__(self, vc: VolumeS3Config) -> None:
            super().__init__(vol_dir)

        async def health_check(self) -> dict[str, object]:
            return {"ok": True, "backend": "mock_s3"}

    monkeypatch.setattr("comfyui_remote.server.create_storage_backend", lambda vc: _OkS3(vc))

    cfg = RemoteConfig(
        runpod=RunPodConfig(
            api_key="rpa_valid",
            endpoint_id="ep-mismatch",
            api_base_url=base_url,
            control_api_base_url=base_url,
            max_retries=0,
        ),
        volume=VolumeS3Config(
            access_key="ak",
            secret_key="sk",
            volume_id="vol-a",
            region="eu-ro-1",
        ),
        server=ServerConfig(
            data_dir=tmp_path / "data",
            env_file_path=tmp_path / ".env",
            auto_sync_on_startup=False,
        ),
    )
    proxy = ComfyRemoteServer(cfg)
    client = await aiohttp_client(proxy.app)

    st = await (await client.get("/api/remote/setup/status")).json()
    assert st["drift"]["detected"] is True
    assert any(i["kind"] == "volume_endpoint_mismatch" for i in st["drift"]["items"])
    assert st["drift"]["flags"]["clear_volume"] is False
    assert st["drift"]["flags"]["clear_endpoint"] is True

    # Simulate RunPod API unreachable / auth failure -> NEVER falsely flag drift!
    proxy.control.config.control_api_base_url = "http://127.0.0.1:1/v2"
    st_offline = await (await client.get("/api/remote/setup/status")).json()
    assert st_offline["drift"]["detected"] is False

    await client.close()
