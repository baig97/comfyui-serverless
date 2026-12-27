"""Production CLI for ComfyUI Remote (`comfyui-remote`)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from typing import Any

from comfyui_remote import __version__
from comfyui_remote.config import RemoteConfig, load_config
from comfyui_remote.metadata_sync import MetadataSyncService
from comfyui_remote.node_manager import LocalNodeManager
from comfyui_remote.runpod_client import RunPodClient
from comfyui_remote.server import ComfyRemoteServer
from comfyui_remote.storage import create_storage_backend


def _setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="comfyui-remote",
        description="Local ComfyUI Web UI backed by RunPod Serverless and persistent Network Volumes.",
    )
    parser.add_argument("--version", action="version", version=f"comfyui-remote {__version__}")
    parser.add_argument("--config", "-c", help="Path to optional YAML config file")
    parser.add_argument("--env-file", help="Path to .env file")
    parser.add_argument("--log-level", help="Logging level (DEBUG, INFO, WARNING, ERROR)")

    sub = parser.add_subparsers(dest="command", required=True)

    # serve
    p_serve = sub.add_parser("serve", help="Start the local ComfyUI Remote web server")
    p_serve.add_argument("--host", help="Bind host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, help="Bind port (default: 8188)")
    p_serve.add_argument("--data-dir", help="Local state/cache directory")
    p_serve.add_argument("--local-volume", help="Use a local directory instead of RunPod S3")
    p_serve.add_argument("--no-auto-sync", action="store_true", help="Skip S3 metadata sync on startup")

    # sync
    sub.add_parser("sync", help="Sync _meta bundle and model lists from RunPod Network Volume (no GPU)")

    # introspect
    p_intro = sub.add_parser(
        "introspect",
        help="Trigger a RunPod Serverless introspect job to update /object_info & custom node JS",
    )
    p_intro.add_argument("--timeout", type=float, default=180.0, help="Timeout in seconds")

    # models
    p_models = sub.add_parser("models", help="List models on the RunPod Network Volume via S3 API")
    p_models.add_argument("folder", nargs="?", help="Optional model category (e.g., checkpoints, loras)")

    # doctor
    sub.add_parser("doctor", help="Check local environment, S3 volume access, and RunPod endpoint health")

    # nodes
    p_nodes = sub.add_parser("nodes", help="Manage custom nodes on the RunPod Network Volume")
    nodes_sub = p_nodes.add_subparsers(dest="nodes_command", required=True)
    nodes_sub.add_parser("list", help="List installed custom node packs (from volume _meta, 0 GPU)")
    p_n_inst = nodes_sub.add_parser("install", help="Install a custom node pack (Registry ID or git URL) on RunPod")
    p_n_inst.add_argument("target", help="Comfy Registry pack ID or git repository URL")
    p_n_inst.add_argument("--version", default="latest", help="Registry pack version (default: latest)")
    p_n_push = nodes_sub.add_parser(
        "push",
        help="Package a local dev extension as a deterministic zip, upload to RunPod S3, and install it",
    )
    p_n_push.add_argument(
        "target",
        nargs="?",
        help="Local extension folder path (omit to check/push all missing or updated packs in local_extensions)",
    )
    p_n_un = nodes_sub.add_parser("uninstall", help="Uninstall a runtime custom node pack")
    p_n_un.add_argument("pack_id", help="Pack ID or directory name")
    p_n_en = nodes_sub.add_parser("enable", help="Enable a disabled runtime custom node pack")
    p_n_en.add_argument("pack_id", help="Pack ID or directory name")
    p_n_dis = nodes_sub.add_parser("disable", help="Disable a runtime custom node pack")
    p_n_dis.add_argument("pack_id", help="Pack ID or directory name")
    p_n_upd = nodes_sub.add_parser("update", help="Update one or all runtime custom node packs")
    p_n_upd.add_argument("pack_id", nargs="?", help="Pack ID to update (omit with --all to update all)")
    p_n_upd.add_argument("--all", action="store_true", dest="update_all", help="Update all runtime packs")
    p_n_exp = nodes_sub.add_parser(
        "export", help="Export installed custom nodes as a worker/custom_nodes.txt list for Docker baking"
    )
    p_n_exp.add_argument("--output", "-o", help="Write output to file path instead of stdout")

    return parser


async def _cmd_serve(cfg: RemoteConfig) -> int:
    server = ComfyRemoteServer(cfg)
    await server.run()
    return 0


async def _cmd_sync(cfg: RemoteConfig) -> int:
    cfg.server.ensure_directories()
    storage = create_storage_backend(cfg.volume)
    meta = MetadataSyncService(cfg, storage)
    result = await meta.sync_from_volume(force=True)
    print(json.dumps(result, indent=2))
    return 0


async def _cmd_introspect(cfg: RemoteConfig, timeout: float) -> int:
    cfg.server.ensure_directories()
    storage = create_storage_backend(cfg.volume)
    rp = RunPodClient(cfg.runpod)
    try:
        meta = MetadataSyncService(cfg, storage, rp)
        result = await meta.trigger_remote_introspect(timeout_seconds=timeout)
        print(json.dumps(result, indent=2))
        return 0
    finally:
        await rp.close()


async def _cmd_models(cfg: RemoteConfig, folder: str | None) -> int:
    cfg.server.ensure_directories()
    storage = create_storage_backend(cfg.volume)
    meta = MetadataSyncService(cfg, storage)
    if folder:
        files = await meta.get_model_filenames(folder)
        if files is None:
            print(f"Unknown model category: {folder}", file=sys.stderr)
            return 1
        print(json.dumps({folder: files}, indent=2))
    else:
        types = await meta.get_model_types()
        out = {}
        for t in types:
            files = await meta.get_model_filenames(t) or []
            if files:
                out[t] = files
        print(json.dumps(out, indent=2))
    return 0


async def _cmd_doctor(cfg: RemoteConfig) -> int:
    cfg.server.ensure_directories()
    storage = create_storage_backend(cfg.volume)
    rp = RunPodClient(cfg.runpod)
    try:
        storage_status = await storage.health_check()
        runpod_status: dict[str, Any] = {"configured": rp.configured}
        if rp.configured:
            try:
                runpod_status["health"] = await rp.health()
                runpod_status["ok"] = True
            except Exception as exc:
                runpod_status["ok"] = False
                runpod_status["error"] = str(exc)
        else:
            runpod_status["ok"] = False
            runpod_status["error"] = "RUNPOD_API_KEY and/or RUNPOD_ENDPOINT_ID not set"

        meta = MetadataSyncService(cfg, storage, rp)
        report = {
            "version": __version__,
            "assets_enabled": False,
            "data_dir": str(cfg.server.data_dir),
            "storage": storage_status,
            "runpod": runpod_status,
            "cached_snapshot": meta.has_remote_snapshot(),
            "manifest": meta.get_manifest(),
        }
        print(json.dumps(report, indent=2))
        return 0 if (storage_status.get("ok") and runpod_status.get("ok")) else 1
    finally:
        await rp.close()


class _CLILogSink:
    async def send_json(self, event: str, data: Any, sid: str | None = None) -> None:
        if event == "logs" and isinstance(data, dict):
            for entry in data.get("entries") or []:
                msg = entry.get("m", "")
                if msg:
                    print(msg, end="", file=sys.stderr, flush=True)


async def _cmd_nodes(cfg: RemoteConfig, args: argparse.Namespace) -> int:
    cfg.server.ensure_directories()
    storage = create_storage_backend(cfg.volume)
    rp = RunPodClient(cfg.runpod)
    try:
        meta = MetadataSyncService(cfg, storage, rp)
        mgr = LocalNodeManager(cfg, rp, meta, _CLILogSink())

        subcmd = args.nodes_command
        if subcmd == "list":
            await meta.sync_from_volume(force=True)
            print(json.dumps(mgr.get_installed_packs(), indent=2))
            return 0

        if subcmd == "export":
            await meta.sync_from_volume(force=True)
            text = mgr.export_custom_nodes_txt()
            if args.output:
                from pathlib import Path

                Path(args.output).write_text(text, encoding="utf-8")
                print(f"Exported custom nodes list to {args.output}")
            else:
                print(text, end="")
            return 0

        if subcmd == "push":
            from pathlib import Path
            from comfyui_remote.local_extensions import LocalExtensionsService

            local_svc = LocalExtensionsService(
                get_config=lambda: cfg,
                get_storage=lambda: storage,
                get_metadata=lambda: meta,
                get_node_manager=lambda: mgr,
            )
            await meta.sync_from_volume(force=True)
            if args.target:
                res = await local_svc.install_pack_path(Path(args.target), client_id="cli")
                print(json.dumps(res, indent=2))
                return 0 if res.get("success") else 1
            res = await local_svc.install_selected(names=None, client_id="cli")
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 1

        if subcmd == "install":
            target = str(args.target).strip()
            if target.startswith(("http://", "https://", "git@")):
                params = {"repository": target}
            else:
                params = {"id": target, "selected_version": args.version}
            task = await mgr.run_task_and_wait("install", params)
        elif subcmd in ("uninstall", "enable", "disable"):
            task = await mgr.run_task_and_wait(subcmd, {"node_name": args.pack_id})
        elif subcmd == "update":
            if args.update_all or not args.pack_id:
                task = await mgr.run_task_and_wait("update_all", {})
            else:
                task = await mgr.run_task_and_wait("update", {"node_name": args.pack_id})
        else:
            return 2

        print(
            json.dumps(
                {
                    "ok": task.success,
                    "result": task.result_message,
                    "installed_packs": task.installed_packs,
                },
                indent=2,
            )
        )
        return 0 if task.success else 1
    finally:
        await rp.close()


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    overrides: dict[str, dict[str, Any]] = {"server": {}, "volume": {}}
    if args.log_level:
        overrides["server"]["log_level"] = args.log_level
    if args.command == "serve":
        if args.host:
            overrides["server"]["host"] = args.host
        if args.port:
            overrides["server"]["port"] = args.port
        if args.data_dir:
            overrides["server"]["data_dir"] = args.data_dir
        if args.local_volume:
            overrides["volume"]["local_volume_root"] = args.local_volume
        if args.no_auto_sync:
            overrides["server"]["auto_sync_on_startup"] = False

    cfg = load_config(config_file=args.config, env_file=args.env_file, overrides=overrides)
    _setup_logging(cfg.server.log_level)

    try:
        if args.command == "serve":
            code = asyncio.run(_cmd_serve(cfg))
        elif args.command == "sync":
            code = asyncio.run(_cmd_sync(cfg))
        elif args.command == "introspect":
            code = asyncio.run(_cmd_introspect(cfg, timeout=args.timeout))
        elif args.command == "models":
            code = asyncio.run(_cmd_models(cfg, folder=args.folder))
        elif args.command == "doctor":
            code = asyncio.run(_cmd_doctor(cfg))
        elif args.command == "nodes":
            code = asyncio.run(_cmd_nodes(cfg, args))
        else:
            code = 2
    except KeyboardInterrupt:
        code = 0
    sys.exit(code)


if __name__ == "__main__":
    main()
