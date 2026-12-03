"""SQLite 持久化层。

所有写操作通过一把进程内锁串行化，并使用 ``BEGIN IMMEDIATE``，保证
"各组同时上报、以入账先后为准" 的语义：任何一次上报要么完整地排在另一次
之前，要么完整地排在其后，不会被交错。事件表自增的 ``seq`` 就是入账序号。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


SCHEMA = """
CREATE TABLE IF NOT EXISTS rooms (
    code       TEXT PRIMARY KEY,
    status     TEXT NOT NULL CHECK (status IN ('pending', 'cleared')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS doors (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    room_a     TEXT NOT NULL REFERENCES rooms(code),
    room_b     TEXT NOT NULL REFERENCES rooms(code),
    is_open    INTEGER NOT NULL CHECK (is_open IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_doors_room_a ON doors(room_a);
CREATE INDEX IF NOT EXISTS idx_doors_room_b ON doors(room_b);

CREATE TABLE IF NOT EXISTS tickets (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    anchor         TEXT NOT NULL REFERENCES rooms(code),
    status         TEXT NOT NULL CHECK (status IN ('open', 'completed', 'invalidated')),
    issued_revision INTEGER NOT NULL,
    created_at     TEXT NOT NULL,
    completed_at   TEXT,
    invalidated_at TEXT,
    invalid_reason TEXT
);

CREATE TABLE IF NOT EXISTS ticket_rooms (
    ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    room_code TEXT NOT NULL REFERENCES rooms(code),
    PRIMARY KEY (ticket_id, room_code)
);

CREATE TABLE IF NOT EXISTS events (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Database:
    """单连接 + RLock 的 SQLite 封装。

    单进程运行时这把锁就是全局入账顺序；即使多进程部署，``BEGIN IMMEDIATE``
    也会在文件层把写事务串行化。
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(SCHEMA)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS scope (id INTEGER PRIMARY KEY CHECK (id = 1), "
            "revision INTEGER NOT NULL)"
        )
        self._conn.execute(
            "INSERT OR IGNORE INTO scope(id, revision) VALUES (1, 0)"
        )

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def add_event(conn: sqlite3.Connection, kind: str, payload: dict) -> int:
    """写入一条账目，返回单调递增的入账序号。"""
    cursor = conn.execute(
        "INSERT INTO events(kind, payload, created_at) VALUES (?, ?, ?)",
        (kind, json.dumps(payload, ensure_ascii=False, sort_keys=True), utc_now()),
    )
    return int(cursor.lastrowid)
