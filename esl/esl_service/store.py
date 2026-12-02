"""SQLite 事件日志：唯一的持久化事实来源。

- append 幂等：event_id 唯一，重复提交返回 False（配合命令层幂等）。
- 重启后 load_all() 全量重放即可恢复所有投影（含消费者凭据）。
"""
from __future__ import annotations

import json
import sqlite3
import threading


class EventStore:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id       TEXT NOT NULL UNIQUE,
                    type           TEXT NOT NULL,
                    ltime_counter  INTEGER NOT NULL,
                    ltime_node     TEXT NOT NULL,
                    payload        TEXT NOT NULL
                )
                """
            )
            self._conn.commit()

    def append(self, event: dict) -> bool:
        """写入事件；event_id 已存在时返回 False（幂等重放）。"""
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO events(event_id, type, ltime_counter, ltime_node, payload)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        event["event_id"],
                        event["type"],
                        int(event["ltime"]["counter"]),
                        str(event["ltime"]["node"]),
                        json.dumps(event["payload"], ensure_ascii=False, sort_keys=True),
                    ),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def load_all(self) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, type, ltime_counter, ltime_node, payload"
                " FROM events ORDER BY seq"
            ).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "type": r["type"],
                "ltime": {"counter": r["ltime_counter"], "node": r["ltime_node"]},
                "payload": json.loads(r["payload"]),
            }
            for r in rows
        ]

    def reset(self) -> None:
        """清空事件日志（仅用于演示/测试环境）。"""
        with self._lock:
            self._conn.execute("DELETE FROM events")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
