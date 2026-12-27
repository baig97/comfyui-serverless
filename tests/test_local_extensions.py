"""Tests for local dev extension discovery, deterministic zip hashing, S3 staging,
worker `archive_volume_key` extraction, and server routes.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from comfyui_remote.config import RemoteConfig, RunPodConfig, ServerConfig, VolumeS3Config
from comfyui_remote.local_extensions import (
    build_deterministic_zip,
    compare_with_installed,
    discover_local_extensions,
)
from comfyui_remote.server import ComfyRemoteServer
from worker.handler import ComfyWorkerBridge, scan_installed_custom_nodes


def _make_sample_pack(root: Path, name: str = "comfyui-gnm-avatar", body: str = "NODE = 1\n") -> Path:
    pack = root / name
    pack.mkdir(parents=True, exist_ok=True)
    (pack / "__init__.py").write_text(body, encoding="utf-8")
    (pack / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "0.2.0"\n',
        encoding="utf-8",
    )
    (pack / "web").mkdir(exist_ok=True)
    (pack / "web" / "widget.js").write_text("export const x = 1;\n", encoding="utf-8")
    return pack


def test_deterministic_zip_ignores_mtimes_and_junk_and_tracks_changes(tmp_path: Path) -> None:
    pack = _make_sample_pack(tmp_path)
    # Add ignored dev junk
    (pack / ".git").mkdir()
    (pack / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (pack / "__pycache__").mkdir()
    (pack / "__pycache__" / "mod.cpython-311.pyc").write_bytes(b"\x00\x01")
    (pack / ".DS_Store").write_bytes(b"junk")
    (pack / ".comfyui_remote_pack.json").write_text('{"ignored": true}', encoding="utf-8")

    zip1, hash1, count1 = build_deterministic_zip(pack)
    assert count1 == 3  # __init__.py, pyproject.toml, web/widget.js

    # Change mtimes dramatically -> zip bytes & hash MUST remain identical!
    future = time.time() + 86400
    os.utime(pack / "__init__.py", (future, future))
    os.utime(pack / "web" / "widget.js", (future + 100, future + 100))
    zip2, hash2, count2 = build_deterministic_zip(pack)
    assert zip1 == zip2
    assert hash1 == hash2
    assert count2 == 3

    # Edit a code byte -> hash MUST change!
    (pack / "__init__.py").write_text("NODE = 2\n", encoding="utf-8")
    _, hash3, _ = build_deterministic_zip(pack)
    assert hash3 != hash1


def test_deterministic_zip_rejects_escaping_symlink(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("nope", encoding="utf-8")
    pack = _make_sample_pack(tmp_path / "exts")
    (pack / "escape.txt").symlink_to(secret)

    with pytest.raises(ValueError, match="Symlink escapes"):
        build_deterministic_zip(pack)


def test_discover_and_compare_statuses(tmp_path: Path) -> None:
    ext_root = tmp_path / "local_extensions"
    p_new = _make_sample_pack(ext_root, "pack-new")
    p_same = _make_sample_pack(ext_root, "pack-same")
    p_upd = _make_sample_pack(ext_root, "pack-updated")
    p_ovr = _make_sample_pack(ext_root, "pack-override")
    # Non-pack folder should be skipped
    (ext_root / "random-notes").mkdir(parents=True)
    (ext_root / "random-notes" / "readme.txt").write_text("hi", encoding="utf-8")

    packs = discover_local_extensions([ext_root])
    assert [p.dir_name for p in packs] == ["pack-new", "pack-override", "pack-same", "pack-updated"]

    same_hash = build_deterministic_zip(p_same)[1]
    installed = {
        "pack-same": {
            "cnr_id": "pack-same",
            "dir_name": "pack-same",
            "origin": "local_dev",
            "content_hash": same_hash,
            "ver": "0.2.0",
        },
        "pack-updated": {
            "cnr_id": "pack-updated",
            "dir_name": "pack-updated",
            "origin": "local_dev",
            "content_hash": "deadbeef" * 8,
            "ver": "0.1.0",
        },
        "pack-override": {
            "cnr_id": "pack-override",
            "dir_name": "pack-override",
            "source": "volume",
            "ver": "0.1.0",
        },
    }
    rows = {r["dir_name"]: r for r in compare_with_installed(packs, installed)}
    assert rows["pack-new"]["status"] == "not_installed"
    assert rows["pack-same"]["status"] == "up_to_date"
    assert rows["pack-updated"]["status"] == "updated"
    assert rows["pack-override"]["status"] == "override"
    assert p_new.exists() and p_upd.exists() and p_ovr.exists()


async def test_worker_install_from_archive_volume_key(tmp_path: Path) -> None:
    ext_root = tmp_path / "local_extensions"
    pack = _make_sample_pack(ext_root, "comfyui-gnm-avatar")
    zip_bytes, content_hash, _ = build_deterministic_zip(pack)

    vol_root = tmp_path / "vol"
    uploads_dir = vol_root / "runtime" / "_uploads"
    uploads_dir.mkdir(parents=True)
    archive_key = f"runtime/_uploads/comfyui-gnm-avatar-{content_hash[:12]}.zip"
    (vol_root / archive_key).write_bytes(zip_bytes)

    bridge = ComfyWorkerBridge(
        volume_root=vol_root,
        baked_custom_nodes_dir=tmp_path / "baked_nodes",
    )

    # Path traversal must be rejected
    bad_events = [
        e
        async for e in bridge.manage_nodes(
            {
                "action": "install",
                "params": {"id": "evil", "archive_volume_key": "../etc/passwd"},
                "skip_restart": True,
                "skip_introspect": True,
            }
        )
    ]
    assert bad_events[-1]["kind"] == "manage_complete"
    assert bad_events[-1]["success"] is False

    # Valid upload extracts cleanly, records hash + origin, and cleans up staged zip
    events = [
        e
        async for e in bridge.manage_nodes(
            {
                "action": "install",
                "params": {
                    "id": "comfyui-gnm-avatar",
                    "dir_name": "comfyui-gnm-avatar",
                    "version": "0.2.0",
                    "archive_volume_key": archive_key,
                    "content_hash": content_hash,
                    "origin": "local_dev",
                },
                "skip_restart": True,
                "skip_introspect": True,
            }
        )
    ]
    done = events[-1]
    assert done["kind"] == "manage_complete"
    assert done["success"] is True

    installed_dir = vol_root / "runtime" / "custom_nodes" / "comfyui-gnm-avatar"
    assert (installed_dir / "__init__.py").is_file()
    assert (installed_dir / "web" / "widget.js").is_file()
    assert not (vol_root / archive_key).exists()  # staged zip cleaned up

    scanned = scan_installed_custom_nodes([installed_dir.parent])
    assert scanned["comfyui-gnm-avatar"]["origin"] == "local_dev"
    assert scanned["comfyui-gnm-avatar"]["content_hash"] == content_hash


async def test_e2e_local_extensions_routes_install_and_update_detection(
    aiohttp_server, aiohttp_client, tmp_path: Path
) -> None:
    vol_dir = tmp_path / "vol"
    (vol_dir / "_meta").mkdir(parents=True)
    ext_root = tmp_path / "local_extensions"
    pack = _make_sample_pack(ext_root, "comfyui-gnm-avatar")

    bridge = ComfyWorkerBridge(
        volume_root=vol_dir,
        baked_custom_nodes_dir=tmp_path / "baked_nodes",
    )
    jobs: dict[str, list[dict[str, Any]]] = {}

    async def handle_run(request: web.Request) -> web.Response:
        body = await request.json()
        jid = f"rp-local-{len(jobs) + 1}"
        inp = dict(body.get("input") or {})
        inp["skip_restart"] = True
        inp["skip_introspect"] = True
        out: list[dict[str, Any]] = []
        async for evt in bridge.manage_nodes(inp):
            out.append(evt)
        # Write _meta/installed_nodes.json just like worker introspect does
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

    # 1. Initially detected as `not_installed`
    st1 = await (await client.get("/api/remote/local-extensions")).json()
    assert st1["pending_count"] == 1
    assert st1["extensions"][0]["dir_name"] == "comfyui-gnm-avatar"
    assert st1["extensions"][0]["status"] == "not_installed"

    # 2. Install via route -> uploads deterministic zip to volume, runs worker, flips to `up_to_date`
    inst_resp = await client.post(
        "/api/remote/local-extensions/install",
        json={"names": ["comfyui-gnm-avatar"]},
    )
    assert inst_resp.status == 200
    inst = await inst_resp.json()
    assert inst["ok"] is True
    assert inst["results"][0]["success"] is True
    assert inst["status"]["pending_count"] == 0
    assert inst["status"]["extensions"][0]["status"] == "up_to_date"

    # 3. Edit a single line locally -> immediately detected as `updated`!
    (pack / "__init__.py").write_text("NODE = 999\n", encoding="utf-8")
    st2 = await (await client.get("/api/remote/local-extensions")).json()
    assert st2["pending_count"] == 1
    assert st2["update_count"] == 1
    assert st2["extensions"][0]["status"] == "updated"

    await client.close()


async def test_worker_uv_command_omits_upgrade_strategy_and_rolls_back_failed_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vol_root = tmp_path / "vol"
    uploads = vol_root / "runtime" / "_uploads"
    uploads.mkdir(parents=True)

    # Create a stale abandoned upload (>1h old) that should be swept automatically
    stale_zip = uploads / "abandoned-old.zip"
    stale_zip.write_bytes(b"old")
    old_ts = time.time() - 7200
    os.utime(stale_zip, (old_ts, old_ts))

    # Build a valid extension zip WITH requirements.txt
    pack = _make_sample_pack(tmp_path / "exts", "req-pack")
    (pack / "requirements.txt").write_text("scipy\n", encoding="utf-8")
    zip_bytes, content_hash, _ = build_deterministic_zip(pack)
    archive_key = f"runtime/_uploads/req-pack-{content_hash[:12]}.zip"
    (vol_root / archive_key).write_bytes(zip_bytes)

    bridge = ComfyWorkerBridge(
        volume_root=vol_root,
        baked_custom_nodes_dir=tmp_path / "baked",
    )

    seen_cmds: list[list[str]] = []

    async def _fake_stream(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None, timeout: float = 180.0):
        seen_cmds.append(list(cmd))
        yield ("log", "error: simulated install failure")
        yield ("exit", 2)

    monkeypatch.setattr("worker.handler.shutil.which", lambda name: "/usr/local/bin/uv" if name == "uv" else None)
    monkeypatch.setattr(bridge, "_stream_subprocess", _fake_stream)

    events = [
        e
        async for e in bridge.manage_nodes(
            {
                "action": "install",
                "params": {
                    "id": "req-pack",
                    "dir_name": "req-pack",
                    "archive_volume_key": archive_key,
                    "content_hash": content_hash,
                    "origin": "local_dev",
                },
                "skip_restart": True,
                "skip_introspect": True,
            }
        )
    ]
    assert events[-1]["success"] is False
    assert seen_cmds, "Expected uv pip install command to be invoked"
    assert seen_cmds[0][0] == "/usr/local/bin/uv"
    assert "--upgrade-strategy" not in seen_cmds[0]
    # Fresh half-installed pack must be rolled back on dependency failure
    assert not (vol_root / "runtime" / "custom_nodes" / "req-pack").exists()
    # Stale upload must have been swept automatically
    assert not stale_zip.exists()
    assert not (vol_root / archive_key).exists()
