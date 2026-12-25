"""Local persistent history store (SQLite with WAL mode).

Note: This is NOT ComfyUI's disabled asset catalog (`comfyui.db`). It is a tiny,
local-only store owned exclusively by the local proxy process so that your
`/api/history` and `/api/jobs` survive proxy restarts.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

MAX_HISTORY_ITEMS = 10000


class HistoryStore:
    """Thread-safe local SQLite store for ComfyUI prompt execution history."""

    def __init__(self, db_path: Path, max_items: int = MAX_HISTORY_ITEMS) -> None:
        self.db_path = db_path
        self.max_items = max_items
        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS history (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                prompt_id TEXT UNIQUE NOT NULL,
                created_at REAL NOT NULL,
                payload_json TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_history_prompt_id ON history(prompt_id)"
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def save(self, prompt_id: str, history_entry: dict[str, Any]) -> None:
        payload = json.dumps(history_entry, separators=(",", ":"))
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO history (prompt_id, created_at, payload_json)
                VALUES (?, ?, ?)
                ON CONFLICT(prompt_id) DO UPDATE SET
                    created_at = excluded.created_at,
                    payload_json = excluded.payload_json
                """,
                (prompt_id, now, payload),
            )
            # Prune oldest rows if exceeding max_items
            self._conn.execute(
                """
                DELETE FROM history
                WHERE seq NOT IN (
                    SELECT seq FROM history ORDER BY seq DESC LIMIT ?
                )
                """,
                (self.max_items,),
            )
            self._conn.commit()

    def get(
        self,
        prompt_id: str | None = None,
        max_items: int | None = None,
        offset: int = -1,
    ) -> dict[str, Any]:
        with self._lock:
            if prompt_id is not None:
                row = self._conn.execute(
                    "SELECT payload_json FROM history WHERE prompt_id = ?",
                    (prompt_id,),
                ).fetchone()
                if row is None:
                    return {}
                return {prompt_id: json.loads(row[0])}

            rows = self._conn.execute(
                "SELECT prompt_id, payload_json FROM history ORDER BY seq ASC"
            ).fetchall()

        total = len(rows)
        if offset < 0 and max_items is not None:
            start = max(0, total - max_items)
        elif offset >= 0:
            start = offset
        else:
            start = 0

        sliced = rows[start:]
        if max_items is not None:
            sliced = sliced[:max_items]

        return {pid: json.loads(payload) for pid, payload in sliced}

    def delete(self, prompt_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM history WHERE prompt_id = ?", (prompt_id,)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def clear(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM history")
            self._conn.commit()
