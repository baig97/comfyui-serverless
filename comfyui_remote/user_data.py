"""Local UserManager and AppSettings implementing ComfyUI's user & workflow storage routes."""

from __future__ import annotations

import glob
import json
import logging
import mimetypes
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any
from urllib import parse

from aiohttp import web

from comfyui_remote.media import is_dangerous_content_type

logger = logging.getLogger(__name__)


def _file_info(path: str, relative_to: str) -> dict[str, Any]:
    st = os.stat(path)
    return {
        "path": os.path.relpath(path, relative_to).replace(os.sep, "/"),
        "size": st.st_size,
        "modified": int(st.st_mtime * 1000),
        "created": int(st.st_ctime * 1000),
    }


def empty_user_css() -> web.Response:
    return web.Response(
        status=200,
        content_type="text/css",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "inline",
            "Cache-Control": "no-cache",
        },
    )


def user_css_file_response(path: Path) -> web.StreamResponse:
    if path.is_file() and not path.is_symlink():
        return web.FileResponse(
            path,
            headers={"Content-Type": "text/css", "Cache-Control": "no-cache"},
        )
    return empty_user_css()


class LocalUserManager:
    """Stores ComfyUI settings, saved workflows, and userdata locally."""

    def __init__(self, user_directory: Path) -> None:
        self.user_directory = user_directory.resolve()
        self.default_user_dir = (self.user_directory / "default").resolve()
        self.default_user_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_user_filepath(
        self, file: str | None, create_dir: bool = True
    ) -> str | None:
        user_root = str(self.default_user_dir)
        if file is None:
            if create_dir:
                os.makedirs(user_root, exist_ok=True)
            return user_root

        if "%" in file:
            file = parse.unquote(file)

        # Reject absolute paths or traversal segments
        if file.startswith("/") or file.startswith("\\"):
            return None
        path = os.path.abspath(os.path.join(user_root, file))
        try:
            if os.path.commonpath((user_root, path)) != user_root:
                return None
        except ValueError:
            return None

        if create_dir:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        return path

    def _settings_path(self) -> Path:
        return self.default_user_dir / "comfy.settings.json"

    def load_settings(self) -> dict[str, Any]:
        p = self._settings_path()
        if not p.is_file():
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Corrupted settings file %s: %s", p, exc)
            return {}

    def save_settings(self, settings: dict[str, Any]) -> None:
        p = self._settings_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".settings_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(settings, fh, indent=4)
            os.replace(tmp, p)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def add_routes(self, routes: web.RouteTableDef) -> None:
        @routes.get("/users")
        async def get_users(request: web.Request) -> web.Response:
            return web.json_response(
                {
                    "storage": "server",
                    "migrated": self.default_user_dir.exists(),
                }
            )

        @routes.get("/settings")
        async def get_settings(request: web.Request) -> web.Response:
            return web.json_response(self.load_settings())

        @routes.get("/settings/{id}")
        async def get_setting(request: web.Request) -> web.Response:
            setting_id = request.match_info.get("id")
            settings = self.load_settings()
            return web.json_response(settings.get(setting_id) if setting_id else None)

        @routes.post("/settings")
        async def post_settings(request: web.Request) -> web.Response:
            new_settings = await request.json()
            if not isinstance(new_settings, dict):
                return web.Response(status=400, text="Settings must be a JSON object")
            merged = {**self.load_settings(), **new_settings}
            self.save_settings(merged)
            return web.Response(status=200)

        @routes.post("/settings/{id}")
        async def post_setting(request: web.Request) -> web.Response:
            setting_id = request.match_info.get("id")
            if not setting_id:
                return web.Response(status=400)
            settings = self.load_settings()
            settings[setting_id] = await request.json()
            self.save_settings(settings)
            return web.Response(status=200)

        @routes.get("/userdata")
        async def list_userdata(request: web.Request) -> web.Response:
            directory = request.rel_url.query.get("dir", "")
            if not directory:
                return web.Response(status=400, text="Directory not provided")

            path = self._resolve_user_filepath(directory, create_dir=False)
            if not path:
                return web.Response(status=403, text="Invalid directory")
            if not os.path.exists(path):
                return web.Response(status=404, text="Directory not found")

            recurse = request.rel_url.query.get("recurse", "").lower() == "true"
            full_info = request.rel_url.query.get("full_info", "").lower() == "true"
            split_path = request.rel_url.query.get("split", "").lower() == "true"

            pattern = (
                os.path.join(glob.escape(path), "**", "*")
                if recurse
                else os.path.join(glob.escape(path), "*")
            )

            results: list[Any] = []
            for full_path in sorted(glob.glob(pattern, recursive=recurse)):
                if not os.path.isfile(full_path):
                    continue
                if full_info:
                    results.append(_file_info(full_path, path))
                else:
                    rel = os.path.relpath(full_path, path).replace(os.sep, "/")
                    results.append([rel] + rel.split("/") if split_path else rel)
            return web.json_response(results)

        @routes.get("/v2/userdata")
        async def list_userdata_v2(request: web.Request) -> web.Response:
            req_rel = parse.unquote(request.rel_url.query.get("path", ""))
            base_path = str(self.default_user_dir)
            target = self._resolve_user_filepath(req_rel or None, create_dir=False)
            if not target:
                return web.Response(status=400, text="Invalid path requested")
            if not os.path.exists(target):
                if target == base_path:
                    return web.json_response([])
                return web.Response(status=404, text="Requested path not found")
            if not os.path.isdir(target):
                return web.Response(status=400, text="Requested path is not a directory")

            results: list[dict[str, Any]] = []
            for root, dirs, files in os.walk(target, topdown=True):
                for d in dirs:
                    dp = os.path.join(root, d)
                    results.append(
                        {
                            "name": d,
                            "path": os.path.relpath(dp, base_path).replace(os.sep, "/"),
                            "type": "directory",
                        }
                    )
                for f in files:
                    fp = os.path.join(root, f)
                    entry: dict[str, Any] = {
                        "name": f,
                        "path": os.path.relpath(fp, base_path).replace(os.sep, "/"),
                        "type": "file",
                    }
                    try:
                        st = os.stat(fp)
                        entry["size"] = st.st_size
                        entry["modified"] = st.st_mtime
                    except OSError:
                        pass
                    results.append(entry)

            results.sort(key=lambda x: (x["type"] != "directory", x["name"].lower()))
            return web.json_response(results)

        def _get_path(
            request: web.Request, check_exists: bool = False, param: str = "file"
        ) -> str | web.Response:
            raw = request.match_info.get(param)
            if not raw:
                return web.Response(status=400)
            resolved = self._resolve_user_filepath(raw, create_dir=not check_exists)
            if not resolved:
                return web.Response(status=403)
            if check_exists and not os.path.exists(resolved):
                return web.Response(status=404)
            return resolved

        @routes.get("/userdata/{file}")
        async def get_userdata(request: web.Request) -> web.StreamResponse:
            raw_name = request.match_info.get("file", "")
            path = _get_path(request, check_exists=True)
            if isinstance(path, web.Response):
                if raw_name == "user.css" and path.status == 404:
                    return empty_user_css()
                return path

            content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
            is_user_css = path == os.path.abspath(os.path.join(str(self.default_user_dir), "user.css"))
            if is_user_css:
                content_type = "text/css"
                disposition = "inline"
            else:
                if is_dangerous_content_type(content_type):
                    content_type = "application/octet-stream"
                disposition = "attachment"

            headers = {
                "Content-Type": content_type,
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": disposition,
            }
            if is_user_css:
                headers["Cache-Control"] = "no-cache"
            return web.FileResponse(path, headers=headers)

        @routes.post("/userdata/{file}")
        async def post_userdata(request: web.Request) -> web.Response:
            path = _get_path(request, check_exists=False)
            if isinstance(path, web.Response):
                return path

            overwrite = request.query.get("overwrite", "true").lower() != "false"
            full_info = request.query.get("full_info", "false").lower() == "true"

            if not overwrite and os.path.exists(path):
                return web.Response(status=409, text="File already exists")

            body = await request.read()
            parent = os.path.dirname(path)
            os.makedirs(parent, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=parent, prefix=".ud_")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(body)
                os.replace(tmp, path)
            except OSError as exc:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                return web.Response(status=400, text=f"Invalid filename: {exc}")

            user_root = str(self.default_user_dir)
            if full_info:
                return web.json_response(_file_info(path, user_root))
            return web.json_response(os.path.relpath(path, user_root).replace(os.sep, "/"))

        @routes.delete("/userdata/{file}")
        async def delete_userdata(request: web.Request) -> web.Response:
            path = _get_path(request, check_exists=True)
            if isinstance(path, web.Response):
                return path
            os.remove(path)
            return web.Response(status=204)

        @routes.post("/userdata/{file}/move/{dest}")
        async def move_userdata(request: web.Request) -> web.Response:
            source = _get_path(request, check_exists=True, param="file")
            if isinstance(source, web.Response):
                return source
            dest = _get_path(request, check_exists=False, param="dest")
            if isinstance(dest, web.Response):
                return dest

            overwrite = request.query.get("overwrite", "true").lower() != "false"
            full_info = request.query.get("full_info", "false").lower() == "true"

            if not overwrite and os.path.exists(dest):
                return web.Response(status=409, text="File already exists")

            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.move(source, dest)
            user_root = str(self.default_user_dir)
            if full_info:
                return web.json_response(_file_info(dest, user_root))
            return web.json_response(os.path.relpath(dest, user_root).replace(os.sep, "/"))
