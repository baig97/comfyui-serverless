"""Tests for LocalUserManager & AppSettings routes (/users, /settings, /userdata, /v2/userdata)."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from aiohttp import web

from comfyui_remote.user_data import LocalUserManager


def _create_app(tmp_path: Path) -> web.Application:
    app = web.Application()
    routes = web.RouteTableDef()
    mgr = LocalUserManager(tmp_path / "user")
    mgr.add_routes(routes)
    app.add_routes(routes)
    return app


async def test_settings_and_users(aiohttp_client, tmp_path: Path) -> None:
    client = await aiohttp_client(_create_app(tmp_path))

    resp = await client.get("/users")
    assert resp.status == 200
    data = await resp.json()
    assert data["storage"] == "server"

    resp = await client.get("/settings")
    assert resp.status == 200
    assert await resp.json() == {}

    resp = await client.post("/settings", json={"Comfy.Theme": "dark", "Comfy.SnapToGrid": True})
    assert resp.status == 200

    resp = await client.post("/settings/Comfy.FontSize", json=14)
    assert resp.status == 200

    resp = await client.get("/settings/Comfy.Theme")
    assert await resp.json() == "dark"

    resp = await client.get("/settings")
    assert await resp.json() == {
        "Comfy.Theme": "dark",
        "Comfy.SnapToGrid": True,
        "Comfy.FontSize": 14,
    }


async def test_userdata_crud_move_xss_and_traversal(aiohttp_client, tmp_path: Path) -> None:
    client = await aiohttp_client(_create_app(tmp_path))

    # Save a workflow JSON
    wf_key = quote("workflows/portrait.json", safe="")
    resp = await client.post(f"/userdata/{wf_key}", data=b'{"nodes": []}')
    assert resp.status == 200
    assert await resp.json() == "workflows/portrait.json"

    # overwrite=false returns 409 Conflict
    resp = await client.post(f"/userdata/{wf_key}?overwrite=false", data=b"{}")
    assert resp.status == 409

    # List via v1 /userdata and /v2/userdata
    resp = await client.get("/userdata?dir=workflows&full_info=true")
    assert resp.status == 200
    items = await resp.json()
    assert len(items) == 1
    assert items[0]["path"] == "portrait.json"

    resp = await client.get("/v2/userdata?path=workflows")
    assert resp.status == 200
    v2_items = await resp.json()
    assert v2_items[0]["name"] == "portrait.json"
    assert v2_items[0]["type"] == "file"

    # Move / rename
    dest_key = quote("workflows/portrait_v2.json", safe="")
    resp = await client.post(f"/userdata/{wf_key}/move/{dest_key}")
    assert resp.status == 200
    assert await resp.json() == "workflows/portrait_v2.json"

    # Upload HTML and verify XSS download headers
    xss_key = quote("evil.html", safe="")
    await client.post(f"/userdata/{xss_key}", data=b"<script>alert(1)</script>")
    resp = await client.get(f"/userdata/{xss_key}")
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "application/octet-stream"
    assert resp.headers["Content-Disposition"] == "attachment"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"

    # user.css returns empty CSS when missing, inline CSS when present
    resp = await client.get("/userdata/user.css")
    assert resp.status == 200
    assert resp.headers["Content-Type"].startswith("text/css")

    # Path traversal blocked
    bad_key = quote("../../etc/passwd", safe="")
    resp = await client.get(f"/userdata/{bad_key}")
    assert resp.status == 403

    # Delete
    resp = await client.delete(f"/userdata/{dest_key}")
    assert resp.status == 204
    resp = await client.get(f"/userdata/{dest_key}")
    assert resp.status == 404
