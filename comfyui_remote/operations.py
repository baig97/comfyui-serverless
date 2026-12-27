"""Lightweight persisted operations store for crash/restart-resumable UI progress.

Tracks:
- `image_rollout`: RunPod Serverless rolling update attempts (`from_digest` -> `target_digest`)
- `local_ext_install`: Scoped local extension upload & RunPod install jobs with isolated logs

Persisted atomically to `<data_dir>/active_ops.json` so refreshing the browser or
restarting `comfyui-remote serve` preserves operation history and lets in-flight
operations re-attach directly to RunPod APIs.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MAX_LOG_LINES_PER_OP = 250
MAX_COMPLETED_OPS = 20

ACTIVE_ROLLOUT_STATUSES = frozenset({"rolling"})
ACTIVE_INSTALL_STATUSES = frozenset({"pending", "uploading", "running"})


class OperationsStore:
    """Thread-safe, atomically persisted store for active & recent background operations."""

    def __init__(self, path: Path) -> None:
        self.path = path.expanduser().resolve()
        self._lock = threading.Lock()
        self._ops: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("ops"), dict):
                self._ops = {
                    str(k): v for k, v in raw["ops"].items() if isinstance(v, dict)
                }
        except Exception as exc:
            logger.warning("Could not load %s (starting fresh): %s", self.path, exc)
            self._ops = {}

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "ops": self._ops}
        data = json.dumps(payload, indent=2)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".ops_tmp_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _prune_locked(self) -> None:
        completed = [
            (op_id, op)
            for op_id, op in self._ops.items()
            if op.get("status") not in (ACTIVE_ROLLOUT_STATUSES | ACTIVE_INSTALL_STATUSES)
        ]
        if len(completed) <= MAX_COMPLETED_OPS:
            return
        completed.sort(key=lambda item: float(item[1].get("updated_at") or 0.0))
        for op_id, _ in completed[: len(completed) - MAX_COMPLETED_OPS]:
            self._ops.pop(op_id, None)

    def create_op(self, kind: str, **fields: Any) -> dict[str, Any]:
        now = time.time()
        op_id = fields.pop("op_id", None) or f"{kind}-{uuid.uuid4().hex[:10]}"
        record: dict[str, Any] = {
            "op_id": op_id,
            "kind": kind,
            "started_at": now,
            "updated_at": now,
            "finished_at": None,
            "log_seq": 0,
            "logs": [],
            **fields,
        }
        with self._lock:
            self._ops[op_id] = record
            self._prune_locked()
            self._save_locked()
            return self._clone(record)

    def update_op(self, op_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            op = self._ops.get(op_id)
            if op is None:
                return None
            op.update(fields)
            op["updated_at"] = time.time()
            self._prune_locked()
            self._save_locked()
            return self._clone(op)

    def append_log(self, op_id: str, line: str) -> dict[str, Any] | None:
        text = str(line).rstrip("\r\n")
        if not text:
            return None
        with self._lock:
            op = self._ops.get(op_id)
            if op is None:
                return None
            seq = int(op.get("log_seq") or 0) + 1
            op["log_seq"] = seq
            entry = {"seq": seq, "t": time.time(), "line": text}
            logs = op.setdefault("logs", [])
            logs.append(entry)
            if len(logs) > MAX_LOG_LINES_PER_OP:
                del logs[:-MAX_LOG_LINES_PER_OP]
            op["updated_at"] = time.time()
            self._save_locked()
            return dict(entry)

    def get_op(self, op_id: str, *, after_seq: int = 0) -> dict[str, Any] | None:
        with self._lock:
            op = self._ops.get(op_id)
            if op is None:
                return None
            return self._clone(op, after_seq=after_seq)

    def list_ops(
        self,
        *,
        kind: str | None = None,
        active_only: bool = False,
        after_seq: int = 0,
    ) -> list[dict[str, Any]]:
        active_set = ACTIVE_ROLLOUT_STATUSES | ACTIVE_INSTALL_STATUSES
        with self._lock:
            items = [
                op
                for op in self._ops.values()
                if (kind is None or op.get("kind") == kind)
                and (not active_only or op.get("status") in active_set)
            ]
            items.sort(key=lambda o: float(o.get("started_at") or 0.0), reverse=True)
            return [self._clone(op, after_seq=after_seq) for op in items]

    def get_active_rollout(self, endpoint_id: str | None = None) -> dict[str, Any] | None:
        for op in self.list_ops(kind="image_rollout", active_only=True):
            if not endpoint_id or op.get("endpoint_id") == endpoint_id:
                return op
        return None

    def get_latest_rollout(self, endpoint_id: str | None = None) -> dict[str, Any] | None:
        for op in self.list_ops(kind="image_rollout", active_only=False):
            if not endpoint_id or op.get("endpoint_id") == endpoint_id:
                return op
        return None

    @staticmethod
    def _clone(op: dict[str, Any], *, after_seq: int = 0) -> dict[str, Any]:
        out = dict(op)
        raw_logs = op.get("logs") or []
        if after_seq > 0:
            out["logs"] = [dict(e) for e in raw_logs if int(e.get("seq") or 0) > after_seq]
        else:
            out["logs"] = [dict(e) for e in raw_logs]
        return out
