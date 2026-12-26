"""Comprehensive unit & E2E tests for custom node management, Manager v4 UI routes,
worker hot-restart & multi-worker revision sync, and opt-in auto-install on queue.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import tarfile
import uuid
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from comfyui_remote.cli import main as cli_main
from comfyui_remote.config import RemoteConfig, RunPodConfig, ServerConfig, VolumeS3Config
from comfyui_remote.server import ComfyRemoteServer
from tests.conftest import make_png_bytes

# Dynamically import worker/handler.py
_HANDLER_PATH = Path(__file__).resolve().parents[1] / "worker" / "handler.py"
_SPEC = importlib.util.spec_from_file_location("worker_handler_nm", _HANDLER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
worker_handler = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(worker_handler)


def _make_zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_tar_gz_bytes(files: dict[str, bytes]) -> bytes:
    buf = BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, BytesIO(data))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Worker-side unit & integration tests (requirements filter, install/toggle/uninstall, revision sync)
# ---------------------------------------------------------------------------


def test_filter_requirements_strips_protected_cuda_packages() -> None:
    raw = """
# comment
torch>=2.4.0
torchvision
torchaudio==2.5.0
nvidia-cudnn-cu12>=9.0
xformers
einops>=0.7.0
scipy
opencv-python-headless>=4.9.0
"""
    filtered = worker_handler.filter_requirements_text(raw)
    lines = [l.strip() for l in filtered.splitlines() if l.strip()]
    assert lines == ["einops>=0.7.0", "scipy", "opencv-python-headless>=4.9.0"]


def test_sanitize_pack_dirname_blocks_traversal() -> None:
    assert worker_handler.sanitize_pack_dirname("https://github.com/org/ComfyUI-Magic.git") == "ComfyUI-Magic"
    assert worker_handler.sanitize_pack_dirname("comfyui-magic-nodes") == "comfyui-magic-nodes"
    with pytest.raises(ValueError):
        worker_handler.sanitize_pack_dirname("...")


async def test_worker_manage_nodes_install_toggle_uninstall_and_revision_sync(
    aiohttp_server, tmp_path: Path
) -> None:
    vol_root = tmp_path / "runpod-volume"
    vol_root.mkdir()
    baked_dir = tmp_path / "baked_custom_nodes"
    baked_dir.mkdir()

    # Create a mock Comfy Registry + download server
    pack_zip = _make_zip_bytes(
        {
            "magic-pack-1.2.0/__init__.py": b"NODE_CLASS_MAPPINGS = {'MagicNode': object}\n",
            "magic-pack-1.2.0/web/magic.js": b"console.log('magic');\n",
            "magic-pack-1.2.0/requirements.txt": b"torch>=2.0\n",  # filtered out -> 0 pip installs needed
        }
    )

    reg_app = web.Application()

    async def reg_install(request: web.Request) -> web.Response:
        pack_id = request.match_info["pack_id"]
        ver = request.rel_url.query.get("version", "1.2.0")
        return web.json_response(
            {
                "version": ver,
                "repository": f"https://github.com/example/{pack_id}",
                "downloadUrl": f"http://{reg_srv.host}:{reg_srv.port}/downloads/{pack_id}.zip",
            }
        )

    async def reg_download(request: web.Request) -> web.Response:
        return web.Response(body=pack_zip, content_type="application/zip")

    reg_app.router.add_get("/nodes/{pack_id}/install", reg_install)
    reg_app.router.add_get("/downloads/{pack_id}.zip", reg_download)
    reg_srv = await aiohttp_server(reg_app)

    # Create a mock ComfyUI server that exposes new node after install
    comfy_app = web.Application()

    async def _object_info(r: web.Request) -> web.Response:
        installed = (vol_root / "runtime" / "custom_nodes" / "magic-pack").is_dir()
        nodes = {"SaveImage": {"input": {"required": {}}, "output": []}}
        if installed:
            nodes["MagicNode"] = {"input": {"required": {}}, "output": ["IMAGE"]}
        return web.json_response(nodes)

    async def _json_ok(payload: Any):
        async def _h(r: web.Request) -> web.Response:
            return web.json_response(payload)
        return _h

    comfy_app.router.add_get("/object_info", _object_info)
    comfy_app.router.add_get("/embeddings", await _json_ok([]))
    comfy_app.router.add_get("/extensions", await _json_ok(["/extensions/magic-pack/magic.js"]))
    async def _magic_js(r: web.Request) -> web.Response:
        return web.Response(text="console.log('magic');", content_type="application/javascript")

    comfy_app.router.add_get("/extensions/magic-pack/magic.js", _magic_js)
    comfy_app.router.add_get("/i18n", await _json_ok({}))
    comfy_app.router.add_get("/workflow_templates", await _json_ok({}))
    comfy_app.router.add_get("/node_replacements", await _json_ok({}))
    comfy_app.router.add_get("/global_subgraphs", await _json_ok({}))
    comfy_app.router.add_get("/models", await _json_ok(["checkpoints"]))
    comfy_app.router.add_get("/system_stats", await _json_ok({"system": {"comfyui_version": "0.3.99"}, "devices": []}))
    comfy_srv = await aiohttp_server(comfy_app)

    restarts_a = {"count": 0}

    async def restart_a() -> None:
        restarts_a["count"] += 1

    worker_a = worker_handler.ComfyWorkerBridge(
        comfy_url=f"http://{comfy_srv.host}:{comfy_srv.port}",
        volume_root=vol_root,
        on_restart_comfyui=restart_a,
        baked_custom_nodes_dir=baked_dir,
        registry_url=f"http://{reg_srv.host}:{reg_srv.port}",
    )

    # Worker B simulates a second warm serverless worker booted BEFORE install
    restarts_b = {"count": 0}

    async def restart_b() -> None:
        restarts_b["count"] += 1

    worker_b = worker_handler.ComfyWorkerBridge(
        comfy_url=f"http://{comfy_srv.host}:{comfy_srv.port}",
        volume_root=vol_root,
        on_restart_comfyui=restart_b,
        baked_custom_nodes_dir=baked_dir,
        registry_url=f"http://{reg_srv.host}:{reg_srv.port}",
    )
    assert worker_b.loaded_nodes_revision is None

    # 1. Install pack on Worker A
    chunks = [
        c
        async for c in worker_a.manage_nodes(
            {"action": "install", "params": {"id": "magic-pack", "selected_version": "1.2.0"}}
        )
    ]
    complete = chunks[-1]
    assert complete["kind"] == "manage_complete"
    assert complete["success"] is True
    assert complete["changed"] is True
    assert restarts_a["count"] == 1
    assert "magic-pack" in complete["installed_packs"]
    assert complete["installed_packs"]["magic-pack"]["enabled"] is True
    assert complete["installed_packs"]["magic-pack"]["ver"] == "1.2.0"

    # Verify _meta/object_info.json was refreshed with MagicNode
    obj_info = json.loads((vol_root / "_meta" / "object_info.json").read_text(encoding="utf-8"))
    assert "MagicNode" in obj_info

    # 2. Multi-worker consistency: Worker B detects the new revision and hot-restarts automatically!
    restarted = await worker_b.ensure_revision_current()
    assert restarted is True
    assert restarts_b["count"] == 1
    assert worker_b.loaded_nodes_revision == complete["revision"]
    # Second check is a no-op
    assert await worker_b.ensure_revision_current() is False

    # 3. Disable & Re-enable pack
    dis_chunks = [
        c async for c in worker_a.manage_nodes({"action": "disable", "params": {"node_name": "magic-pack"}})
    ]
    assert dis_chunks[-1]["success"] is True
    assert dis_chunks[-1]["installed_packs"]["magic-pack"]["enabled"] is False
    assert (vol_root / "runtime" / "custom_nodes" / "magic-pack.disabled").is_dir()

    en_chunks = [
        c async for c in worker_a.manage_nodes({"action": "enable", "params": {"node_name": "magic-pack"}})
    ]
    assert en_chunks[-1]["success"] is True
    assert en_chunks[-1]["installed_packs"]["magic-pack"]["enabled"] is True

    # 4. Uninstall pack
    un_chunks = [
        c async for c in worker_a.manage_nodes({"action": "uninstall", "params": {"node_name": "magic-pack"}})
    ]
    assert un_chunks[-1]["success"] is True
    assert "magic-pack" not in un_chunks[-1]["installed_packs"]


# ---------------------------------------------------------------------------
# 2. Full E2E tests: Manager v4 UI routes, WS live logs, reboot, & opt-in auto-install
# ---------------------------------------------------------------------------


class FakeRunPodWithNodeManager:
    """Simulates RunPod Serverless handling both `manage_nodes` and `execute` jobs."""

    def __init__(self, volume_root: Path) -> None:
        self.volume_root = volume_root
        self.jobs: dict[str, dict[str, Any]] = {}
        self.installed: dict[str, dict[str, Any]] = {}
        self.manage_calls: list[dict[str, Any]] = []
        self.execute_calls: list[dict[str, Any]] = []

    def create_app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/v2/ep_nm/run", self.handle_run)
        app.router.add_get("/v2/ep_nm/stream/{job_id}", self.handle_stream)
        app.router.add_get("/v2/ep_nm/status/{job_id}", self.handle_status)
        app.router.add_get("/v2/ep_nm/health", self.handle_health)
        return app

    async def handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"workers": {"idle": 1, "running": 0}})

    async def handle_run(self, request: web.Request) -> web.Response:
        body = await request.json()
        job_input = body["input"]
        rp_id = f"rp-{uuid.uuid4().hex[:8]}"
        self.jobs[rp_id] = {"status": "IN_PROGRESS", "pending": [], "all": []}
        mode = job_input.get("mode")
        if mode == "manage_nodes":
            self.manage_calls.append(job_input)
            asyncio.create_task(self._run_manage(rp_id, job_input))
        else:
            self.execute_calls.append(job_input)
            asyncio.create_task(self._run_execute(rp_id, job_input))
        return web.json_response({"id": rp_id, "status": "IN_QUEUE"})

    async def _run_manage(self, rp_id: str, job_input: dict[str, Any]) -> None:
        job = self.jobs[rp_id]

        def push(ch: dict[str, Any]) -> None:
            job["pending"].append({"output": ch})
            job["all"].append(ch)

        action = job_input["action"]
        params = job_input.get("params") or {}
        pack_id = str(params.get("id") or params.get("node_name") or "custom-pack")
        ver = str(params.get("selected_version") or "1.0.0")

        push({"kind": "log", "line": f"Starting {action} for {pack_id}..."})
        await asyncio.sleep(0.03)
        push({"kind": "log", "line": f"Installing dependencies for {pack_id} via uv..."})

        if action == "install":
            self.installed[pack_id] = {
                "ver": ver,
                "cnr_id": pack_id,
                "aux_id": f"org/{pack_id}",
                "enabled": True,
                "repository": params.get("repository") or f"https://github.com/org/{pack_id}",
            }
        elif action == "uninstall":
            self.installed.pop(pack_id, None)
        elif action == "disable" and pack_id in self.installed:
            self.installed[pack_id]["enabled"] = False
        elif action == "enable" and pack_id in self.installed:
            self.installed[pack_id]["enabled"] = True

        # Update _meta on shared volume
        meta_dir = self.volume_root / "_meta"
        meta_dir.mkdir(parents=True, exist_ok=True)
        rev = uuid.uuid4().hex
        obj_info: dict[str, Any] = {
            "SaveImage": {"input": {"required": {"images": ["IMAGE", {}]}}, "output": [], "output_node": True},
        }
        ext_files: dict[str, bytes] = {}
        if "comfyui-magic-nodes" in self.installed and self.installed["comfyui-magic-nodes"]["enabled"]:
            obj_info["MagicUpscaleNode"] = {
                "input": {"required": {"scale": ["FLOAT", {"default": 2.0}]}},
                "output": ["IMAGE"],
                "name": "MagicUpscaleNode",
            }
            ext_files["extensions/comfyui-magic-nodes/magic.js"] = b"export const magic = 1;"
        if "super-detailer-pack" in self.installed and self.installed["super-detailer-pack"]["enabled"]:
            obj_info["SuperDetailerNode"] = {
                "input": {"required": {}},
                "output": ["IMAGE"],
                "name": "SuperDetailerNode",
            }

        (meta_dir / "object_info.json").write_text(json.dumps(obj_info), encoding="utf-8")
        (meta_dir / "installed_nodes.json").write_text(json.dumps(self.installed), encoding="utf-8")
        (meta_dir / "import_fail_info.json").write_text("{}", encoding="utf-8")
        (meta_dir / "nodes_revision.json").write_text(json.dumps({"revision": rev}), encoding="utf-8")
        (meta_dir / "manifest.json").write_text(
            json.dumps({"schema_version": 2, "node_count": len(obj_info), "nodes_revision": rev}),
            encoding="utf-8",
        )
        (meta_dir / "extensions.tar.gz").write_bytes(_make_tar_gz_bytes(ext_files))

        push(
            {
                "kind": "manage_complete",
                "action": action,
                "success": True,
                "error": None,
                "changed": True,
                "revision": rev,
                "installed_packs": dict(self.installed),
                "import_fail_info": {},
            }
        )
        job["status"] = "COMPLETED"

    async def _run_execute(self, rp_id: str, job_input: dict[str, Any]) -> None:
        job = self.jobs[rp_id]

        def push(ch: dict[str, Any]) -> None:
            job["pending"].append({"output": ch})
            job["all"].append(ch)

        pid = job_input["prompt_id"]
        out_name = f"auto_{pid[:8]}.png"
        out_path = self.volume_root / "output" / out_name
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(make_png_bytes())

        node_out = {"images": [{"filename": out_name, "subfolder": "", "type": "output"}]}
        push({"kind": "ws_event", "event": "execution_start", "data": {"prompt_id": pid}})
        push({"kind": "ws_event", "event": "executed", "data": {"node": "9", "prompt_id": pid, "output": node_out}})
        push({"kind": "ws_event", "event": "execution_success", "data": {"prompt_id": pid}})
        push({"kind": "complete", "prompt_id": pid, "success": True, "outputs": {"9": node_out}, "meta": {}})
        job["status"] = "COMPLETED"

    async def handle_stream(self, request: web.Request) -> web.Response:
        job = self.jobs[request.match_info["job_id"]]
        drained = list(job["pending"])
        job["pending"].clear()
        return web.json_response({"status": job["status"], "stream": drained})

    async def handle_status(self, request: web.Request) -> web.Response:
        job = self.jobs[request.match_info["job_id"]]
        return web.json_response({"id": request.match_info["job_id"], "status": job["status"], "output": job["all"]})


async def test_e2e_manager_v4_ui_install_logs_extensions_and_reboot(
    aiohttp_server, aiohttp_client, tmp_path: Path
) -> None:
    vol_dir = tmp_path / "volume"
    vol_dir.mkdir()
    fake_rp = FakeRunPodWithNodeManager(vol_dir)
    rp_srv = await aiohttp_server(fake_rp.create_app())

    cfg = RemoteConfig(
        runpod=RunPodConfig(
            api_key="rpa_test",
            endpoint_id="ep_nm",
            api_base_url=f"http://{rp_srv.host}:{rp_srv.port}/v2",
            stream_poll_interval=0.06,
        ),
        volume=VolumeS3Config(local_volume_root=str(vol_dir)),
        server=ServerConfig(
            data_dir=tmp_path / "data",
            enable_manager=True,
            auto_install_missing_nodes=False,  # Option 1 default
            allow_git_url_installs=False,
        ),
    )
    proxy = ComfyRemoteServer(cfg)
    client = await aiohttp_client(proxy.app)

    # 1. Manager v4 feature flags & --enable-manager argv advertised to frontend
    feats = await (await client.get("/api/features")).json()
    assert feats["extension"]["manager"]["supports_v4"] is True
    assert feats["extension"]["manager"]["supports_csrf_post"] is True
    initial_boot_id = feats["server_boot_id"]

    stats = await (await client.get("/api/system_stats")).json()
    assert "--enable-manager" in stats["system"]["argv"]

    legacy = await (await client.get("/manager/is_legacy_manager_ui")).json()
    assert legacy["is_legacy_manager_ui"] is False

    # 2. Policy check: raw git URL install rejected when allow_git_url_installs=False
    r_denied = await client.post(
        "/manager/queue/task",
        json={"kind": "install", "params": {"repository": "https://github.com/untrusted/repo.git"}},
    )
    assert r_denied.status == 403

    # 3. Connect WS, subscribe to logs, and trigger native Manager v4 install task
    ws_events: list[tuple[str, Any]] = []
    log_lines: list[str] = []
    ui_id = "ui-task-install-1"

    async with client.ws_connect("/ws?clientId=browser-nm") as ws:
        await ws.receive_json(timeout=2.0)  # initial status
        sub_r = await client.patch(
            "/internal/logs/subscribe", json={"clientId": "browser-nm", "enabled": True}
        )
        assert sub_r.status == 200

        q_r = await client.post(
            "/manager/queue/task",
            json={
                "kind": "install",
                "params": {"id": "comfyui-magic-nodes", "selected_version": "1.2.0"},
                "ui_id": ui_id,
                "client_id": "browser-nm",
            },
        )
        assert q_r.status == 200
        assert (await q_r.json())["ui_id"] == ui_id

        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            ev = await ws.receive_json(timeout=3.0)
            ws_events.append((ev["type"], ev["data"]))
            if ev["type"] == "logs":
                for entry in ev["data"].get("entries", []):
                    log_lines.append(entry["m"])
            if ev["type"] == "cm-task-completed" and ev["data"]["ui_id"] == ui_id:
                break

        # 4. Trigger Manager reboot -> boot_id rotates and broadcasts feature_flags
        reb = await client.post("/manager/reboot")
        assert reb.status == 200
        ff_msg = None
        for _ in range(5):
            msg = await ws.receive_json(timeout=2.0)
            if msg["type"] == "feature_flags":
                ff_msg = msg
                break
        assert ff_msg is not None
        assert ff_msg["data"]["server_boot_id"] != initial_boot_id

    ev_names = [e[0] for e in ws_events]
    assert "cm-task-started" in ev_names
    assert "cm-task-completed" in ev_names
    assert any("Installing dependencies for comfyui-magic-nodes" in line for line in log_lines)

    # 5. Installed pack, new node schema, and new custom node JS extension are immediately live locally!
    installed = await (await client.get("/customnode/installed")).json()
    assert installed["comfyui-magic-nodes"]["ver"] == "1.2.0"
    assert installed["comfyui-magic-nodes"]["enabled"] is True
    # Also verify /api/v2/ prefix used by comfyui-frontend-package Manager v4
    installed_v2 = await (await client.get("/api/v2/customnode/installed")).json()
    assert installed_v2["comfyui-magic-nodes"]["ver"] == "1.2.0"

    obj_info = await (await client.get("/api/object_info")).json()
    assert "MagicUpscaleNode" in obj_info

    ext_js = await client.get("/extensions/comfyui-magic-nodes/magic.js")
    assert ext_js.status == 200
    assert "export const magic = 1;" in await ext_js.text()

    hist = await (await client.get(f"/manager/queue/history?ui_id={ui_id}")).json()
    assert hist["history"][ui_id]["status"]["status_str"] == "success"

    # 6. With auto_install_missing_nodes=False (Option 1 default), queueing unknown node does NOT auto-install
    before_manage_count = len(fake_rp.manage_calls)
    pid_no_auto = str(uuid.uuid4())
    await client.post(
        "/api/prompt",
        json={
            "prompt_id": pid_no_auto,
            "prompt": {"1": {"class_type": "SuperDetailerNode", "inputs": {}}},
        },
    )
    for _ in range(30):
        jr = await client.get(f"/api/jobs/{pid_no_auto}")
        if jr.status == 200 and (await jr.json())["status"] == "completed":
            break
        await asyncio.sleep(0.05)
    assert len(fake_rp.manage_calls) == before_manage_count
    await client.close()


async def test_e2e_opt_in_silent_auto_install_on_queue(
    aiohttp_server, aiohttp_client, tmp_path: Path
) -> None:
    vol_dir = tmp_path / "volume"
    vol_dir.mkdir()

    fake_rp = FakeRunPodWithNodeManager(vol_dir)
    rp_srv = await aiohttp_server(fake_rp.create_app())

    # Mock Comfy Registry search returning `super-detailer-pack` for `SuperDetailerNode`
    reg_app = web.Application()

    async def reg_search(request: web.Request) -> web.Response:
        name = request.rel_url.query.get("comfy_node_name")
        if name == "SuperDetailerNode":
            return web.json_response(
                {
                    "nodes": [
                        {
                            "id": "super-detailer-pack",
                            "repository": "https://github.com/org/super-detailer-pack",
                        }
                    ]
                }
            )
        return web.json_response({"nodes": []})

    reg_app.router.add_get("/nodes/search", reg_search)
    reg_srv = await aiohttp_server(reg_app)

    cfg = RemoteConfig(
        runpod=RunPodConfig(
            api_key="rpa_test",
            endpoint_id="ep_nm",
            api_base_url=f"http://{rp_srv.host}:{rp_srv.port}/v2",
            stream_poll_interval=0.06,
        ),
        volume=VolumeS3Config(local_volume_root=str(vol_dir)),
        server=ServerConfig(
            data_dir=tmp_path / "data",
            enable_manager=True,
            auto_install_missing_nodes=True,  # Opt-in enabled!
            comfy_registry_url=f"http://{reg_srv.host}:{reg_srv.port}",
        ),
    )
    proxy = ComfyRemoteServer(cfg)
    client = await aiohttp_client(proxy.app)

    # Prompt references `SuperDetailerNode` which is NOT yet in /object_info
    pid = str(uuid.uuid4())
    resp = await client.post(
        "/api/prompt",
        json={
            "prompt_id": pid,
            "prompt": {
                "1": {"class_type": "SuperDetailerNode", "inputs": {}},
                "9": {"class_type": "SaveImage", "inputs": {}},
            },
        },
    )
    assert resp.status == 200

    # Wait for auto-install + prompt execution to complete
    for _ in range(60):
        jr = await client.get(f"/api/jobs/{pid}")
        if jr.status == 200 and (await jr.json())["status"] == "completed":
            break
        await asyncio.sleep(0.05)

    job = await (await client.get(f"/api/jobs/{pid}")).json()
    assert job["status"] == "completed"
    # Verify `manage_nodes(install, super-detailer-pack)` ran automatically BEFORE `execute`!
    assert len(fake_rp.manage_calls) == 1
    assert fake_rp.manage_calls[0]["action"] == "install"
    assert fake_rp.manage_calls[0]["params"]["id"] == "super-detailer-pack"
    assert len(fake_rp.execute_calls) == 1

    # Verify SuperDetailerNode is now visible in local /api/object_info
    obj_info = await (await client.get("/api/object_info")).json()
    assert "SuperDetailerNode" in obj_info
    await client.close()


def test_cli_nodes_list_and_export(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    vol = tmp_path / "vol"
    meta = vol / "_meta"
    meta.mkdir(parents=True)
    (meta / "installed_nodes.json").write_text(
        json.dumps(
            {
                "pack-enabled": {
                    "ver": "1.0.0",
                    "cnr_id": "pack-enabled",
                    "enabled": True,
                    "repository": "https://github.com/org/pack-enabled.git",
                },
                "pack-disabled": {
                    "ver": "0.1.0",
                    "cnr_id": "pack-disabled",
                    "enabled": False,
                    "repository": "https://github.com/org/pack-disabled.git",
                },
            }
        ),
        encoding="utf-8",
    )
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(
        f"""
volume:
  local_volume_root: "{vol}"
server:
  data_dir: "{tmp_path / 'data'}"
""",
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc_list:
        cli_main(["--config", str(cfg_file), "nodes", "list"])
    assert exc_list.value.code == 0
    listed = json.loads(capsys.readouterr().out)
    assert "pack-enabled" in listed
    assert "pack-disabled" in listed

    export_file = tmp_path / "exported_nodes.txt"
    with pytest.raises(SystemExit) as exc_exp:
        cli_main(["--config", str(cfg_file), "nodes", "export", "--output", str(export_file)])
    assert exc_exp.value.code == 0
    capsys.readouterr()
    exported = export_file.read_text(encoding="utf-8")
    assert "https://github.com/org/pack-enabled.git" in exported
    assert "pack-disabled" not in exported


@pytest.mark.asyncio
async def test_worker_install_script_uses_persistent_pip_target_and_constraints(
    tmp_path: Path,
    aiohttp_server: Any,
) -> None:
    """`install.py` must target `/runpod-volume/runtime/site-packages` with base constraints."""
    vol_root = tmp_path / "vol"
    baked_dir = tmp_path / "baked_custom_nodes"
    baked_dir.mkdir(parents=True)
    constraints = tmp_path / "base-constraints.txt"
    constraints.write_text("torch==2.7.0\nnumpy==2.1.0\n", encoding="utf-8")

    # Build a fake registry zip containing only `__init__.py` and `install.py`
    env_dump = tmp_path / "install_env.json"
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("script-pack/__init__.py", "NODE_CLASS_MAPPINGS = {}\n")
        zf.writestr(
            "script-pack/install.py",
            f"import json, os, pathlib\n"
            f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps({{\n"
            f"  'PYTHONPATH': os.environ.get('PYTHONPATH'),\n"
            f"  'PIP_TARGET': os.environ.get('PIP_TARGET'),\n"
            f"  'PIP_UPGRADE_STRATEGY': os.environ.get('PIP_UPGRADE_STRATEGY'),\n"
            f"  'PIP_CONSTRAINT': os.environ.get('PIP_CONSTRAINT'),\n"
            f"}}), encoding='utf-8')\n",
        )
    zip_bytes = buf.getvalue()

    reg_app = web.Application()
    reg_srv_ref: dict[str, str] = {}

    async def handle_node_install(request: web.Request) -> web.Response:
        return web.json_response(
            {
                "version": "1.0.0",
                "repository": "https://github.com/org/script-pack.git",
                "downloadUrl": f"{reg_srv_ref['base']}/dl/script-pack.zip",
            }
        )

    async def handle_dl(request: web.Request) -> web.Response:
        return web.Response(body=zip_bytes, content_type="application/zip")

    reg_app.router.add_get("/nodes/script-pack/install", handle_node_install)
    reg_app.router.add_get("/dl/script-pack.zip", handle_dl)
    reg_srv = await aiohttp_server(reg_app)
    reg_srv_ref["base"] = f"http://{reg_srv.host}:{reg_srv.port}"

    async def _json_ok(payload: Any):
        async def _handler(request: web.Request) -> web.Response:
            return web.json_response(payload)

        return _handler

    comfy_app = web.Application()
    comfy_app.router.add_get("/object_info", await _json_ok({}))
    comfy_app.router.add_get("/extensions", await _json_ok([]))
    comfy_app.router.add_get("/embeddings", await _json_ok([]))
    comfy_app.router.add_get("/i18n", await _json_ok({}))
    comfy_app.router.add_get("/workflow_templates", await _json_ok({}))
    comfy_app.router.add_get("/node_replacements", await _json_ok({}))
    comfy_app.router.add_get("/global_subgraphs", await _json_ok({}))
    comfy_app.router.add_get("/models", await _json_ok([]))
    comfy_app.router.add_get(
        "/system_stats",
        await _json_ok({"system": {"comfyui_version": "0.50.0"}, "devices": []}),
    )
    comfy_srv = await aiohttp_server(comfy_app)

    async def _noop_restart() -> None:
        return None

    worker = worker_handler.ComfyWorkerBridge(
        comfy_url=f"http://{comfy_srv.host}:{comfy_srv.port}",
        volume_root=vol_root,
        on_restart_comfyui=_noop_restart,
        baked_custom_nodes_dir=baked_dir,
        registry_url=reg_srv_ref["base"],
        constraints_file=constraints,
    )

    chunks = [
        c
        async for c in worker.manage_nodes(
            {"action": "install", "params": {"id": "script-pack", "selected_version": "1.0.0"}}
        )
    ]
    assert chunks[-1]["kind"] == "manage_complete"
    assert chunks[-1]["success"] is True

    expected_site_packages = str(vol_root / "runtime" / "site-packages")
    assert (vol_root / "runtime" / "site-packages").is_dir()
    captured = json.loads(env_dump.read_text(encoding="utf-8"))
    assert expected_site_packages in (captured["PYTHONPATH"] or "").split(":")
    assert captured["PIP_TARGET"] == expected_site_packages
    assert captured["PIP_UPGRADE_STRATEGY"] == "only-if-needed"
    assert captured["PIP_CONSTRAINT"] == str(constraints)
