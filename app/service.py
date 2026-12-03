"""闭馆清场领域逻辑：房间状态、开门连通、领单与核销。

规则摘要
--------
* 房间录入时一律为 ``pending``（待查）。
* 一张巡查单的快照 = 领单房间在**当时开门**关系下的整个连通片区。
* 每次范围结构入账（新增房间、新增门、门开闭变化）都会把范围版本
  ``revision`` 单调 +1，并一次性作废**所有**未完成巡查单。作废不可逆，所以
  门即使开过又关回原样，旧单仍然作废，必须重新领单。
* 开门把清空区与待查区接通时，合并后的整片转为待查；关门只改变连通关系，
  不会把房间恢复成清空。
* 所有写操作都在 ``BEGIN IMMEDIATE`` 事务内完成；事件表的自增 ``seq``
  就是入账先后，并发的门况/巡查上报以谁先取得写事务为准。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable

from .db import Database, add_event, utc_now


PENDING = "pending"
CLEARED = "cleared"

TICKET_OPEN = "open"
TICKET_COMPLETED = "completed"
TICKET_INVALIDATED = "invalidated"


class DutyError(Exception):
    """可映射为 HTTP 错误的领域异常。"""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _not_found(what: str) -> DutyError:
    label = {"room": "房间", "door": "门", "ticket": "巡查单"}.get(what, what)
    return DutyError(404, f"{what}_not_found", f"{label}不存在")


def _conflict(code: str, message: str) -> DutyError:
    return DutyError(409, code, message)


@dataclass(frozen=True)
class DoorRef:
    room_a: str
    room_b: str
    is_open: bool


@dataclass(frozen=True)
class ScopeChange:
    """一次范围结构变更的结果。"""

    revision: int
    invalidated_tickets: list[int]


class DutyService:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------ #
    # 读取辅助
    # ------------------------------------------------------------------ #
    @staticmethod
    def _room_codes(conn: sqlite3.Connection) -> set[str]:
        return {r["code"] for r in conn.execute("SELECT code FROM rooms")}

    @staticmethod
    def _statuses(conn: sqlite3.Connection) -> dict[str, str]:
        return {
            r["code"]: r["status"]
            for r in conn.execute("SELECT code, status FROM rooms")
        }

    @staticmethod
    def _open_adjacency(conn: sqlite3.Connection) -> dict[str, set[str]]:
        adjacency: dict[str, set[str]] = {}
        for door in conn.execute("SELECT room_a, room_b FROM doors WHERE is_open = 1"):
            adjacency.setdefault(door["room_a"], set()).add(door["room_b"])
            adjacency.setdefault(door["room_b"], set()).add(door["room_a"])
        return adjacency

    @staticmethod
    def _component(adjacency: dict[str, set[str]], start: str) -> list[str]:
        seen = {start}
        stack = [start]
        while stack:
            current = stack.pop()
            for neighbour in adjacency.get(current, ()):
                if neighbour not in seen:
                    seen.add(neighbour)
                    stack.append(neighbour)
        return sorted(seen)

    @staticmethod
    def _revision(conn: sqlite3.Connection) -> int:
        return int(conn.execute("SELECT revision FROM scope").fetchone()["revision"])

    def _apply_scope_change(
        self, conn: sqlite3.Connection, kind: str, payload: dict
    ) -> ScopeChange:
        """记录一次范围结构变更：版本 +1、作废受影响未完成单、记一笔账。

        必须在写事务内调用。
        """
        conn.execute("UPDATE scope SET revision = revision + 1")
        revision = self._revision(conn)
        invalidated = [
            int(r["id"])
            for r in conn.execute("SELECT id FROM tickets WHERE status = 'open' ORDER BY id")
        ]
        if invalidated:
            conn.executemany(
                "UPDATE tickets SET status = 'invalidated', invalidated_at = ?, "
                "invalid_reason = '巡查期间范围发生变动，需重新领单' "
                "WHERE id = ? AND status = 'open'",
                [(utc_now(), ticket_id) for ticket_id in invalidated],
            )
        add_event(conn, kind, {**payload, "scope_revision": revision})
        return ScopeChange(revision, invalidated)

    # ------------------------------------------------------------------ #
    # 房间与门
    # ------------------------------------------------------------------ #
    def list_rooms(self) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            return [
                {"code": r["code"], "status": r["status"]}
                for r in conn.execute("SELECT code, status FROM rooms ORDER BY code")
            ]

    def room_status(self, code: str) -> dict[str, Any]:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT code, status FROM rooms WHERE code = ?", (code,)
            ).fetchone()
            if row is None:
                raise _not_found("room")
            adjacency = self._open_adjacency(conn)
            return {
                "code": row["code"],
                "status": row["status"],
                "open_component": self._component(adjacency, code),
                "scope_revision": self._revision(conn),
            }

    def list_doors(self) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            return self._doors(conn)

    @staticmethod
    def _doors(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        return [
            {
                "id": int(r["id"]),
                "room_a": r["room_a"],
                "room_b": r["room_b"],
                "is_open": bool(r["is_open"]),
            }
            for r in conn.execute(
                "SELECT id, room_a, room_b, is_open FROM doors ORDER BY id"
            )
        ]

    def setup(self, rooms: Iterable[str], doors: Iterable[DoorRef]) -> dict[str, Any]:
        """批量录入房间与门：整批一个事务、一次范围变更入账。"""
        room_codes = list(rooms)
        door_refs = list(doors)
        if not room_codes and not door_refs:
            raise DutyError(422, "empty_setup", "至少需要一个房间或一扇门")
        for code in room_codes:
            if not code:
                raise DutyError(422, "invalid_room", "房间号不能为空")
            if code != code.strip():
                raise DutyError(422, "invalid_room", "房间号不能含首尾空白")
        duplicated = sorted({c for c in room_codes if room_codes.count(c) > 1})
        if duplicated:
            raise _conflict("room_exists", f"房间号在请求中重复：{', '.join(duplicated)}")

        with self.db.write() as conn:
            existing = self._room_codes(conn)
            clashes = [code for code in room_codes if code in existing]
            if clashes:
                raise _conflict("room_exists", f"房间已存在：{', '.join(clashes)}")

            now = utc_now()
            conn.executemany(
                "INSERT INTO rooms(code, status, created_at) VALUES (?, ?, ?)",
                [(code, PENDING, now) for code in room_codes],
            )
            existing.update(room_codes)

            known_pairs = self._door_pairs(conn)
            inserted_doors: list[dict[str, Any]] = []
            for door in door_refs:
                missing = [r for r in (door.room_a, door.room_b) if r not in existing]
                if missing:
                    raise DutyError(
                        404, "room_not_found", f"房间不存在：{', '.join(missing)}"
                    )
                if door.room_a == door.room_b:
                    raise DutyError(422, "invalid_door", "门不能连接同一房间")
                pair = tuple(sorted((door.room_a, door.room_b)))
                if pair in known_pairs:
                    raise _conflict(
                        "door_exists", f"房间 {pair[0]} 与 {pair[1]} 之间已有门"
                    )
                known_pairs.add(pair)
                door_id = int(
                    conn.execute(
                        "INSERT INTO doors(room_a, room_b, is_open, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (door.room_a, door.room_b, int(door.is_open), now, now),
                    ).lastrowid
                )
                inserted_doors.append(
                    {
                        "id": door_id,
                        "room_a": door.room_a,
                        "room_b": door.room_b,
                        "is_open": bool(door.is_open),
                    }
                )
                if door.is_open:
                    self._merge_components(conn, door.room_a)

            scope = self._apply_scope_change(
                conn, "setup", {"rooms": room_codes, "doors": inserted_doors}
            )
            return {
                "rooms_created": len(room_codes),
                "doors_created": len(inserted_doors),
                "doors": inserted_doors,
                "scope_revision": scope.revision,
                "invalidated_tickets": scope.invalidated_tickets,
            }

    def create_room(self, code: str) -> dict[str, Any]:
        return self.setup([code], [])

    @staticmethod
    def _door_pairs(conn: sqlite3.Connection) -> set[tuple[str, str]]:
        return {
            tuple(sorted((r["room_a"], r["room_b"])))
            for r in conn.execute("SELECT room_a, room_b FROM doors")
        }

    def add_door(self, room_a: str, room_b: str, is_open: bool) -> dict[str, Any]:
        with self.db.write() as conn:
            existing = self._room_codes(conn)
            missing = [r for r in (room_a, room_b) if r not in existing]
            if missing:
                raise DutyError(404, "room_not_found", f"房间不存在：{', '.join(missing)}")
            if room_a == room_b:
                raise DutyError(422, "invalid_door", "门不能连接同一房间")
            pair = tuple(sorted((room_a, room_b)))
            if pair in self._door_pairs(conn):
                raise _conflict("door_exists", f"房间 {pair[0]} 与 {pair[1]} 之间已有门")
            now = utc_now()
            door_id = int(
                conn.execute(
                    "INSERT INTO doors(room_a, room_b, is_open, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (room_a, room_b, int(is_open), now, now),
                ).lastrowid
            )
            door = {
                "id": door_id,
                "room_a": room_a,
                "room_b": room_b,
                "is_open": bool(is_open),
            }
            if is_open:
                self._merge_components(conn, room_a)
            scope = self._apply_scope_change(conn, "door_added", {"door": door})
            return {
                "door": door,
                "changed": True,
                "scope_revision": scope.revision,
                "invalidated_tickets": scope.invalidated_tickets,
            }

    def set_door_state(self, door_id: int, is_open: bool) -> dict[str, Any]:
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT id, room_a, room_b, is_open FROM doors WHERE id = ?",
                (door_id,),
            ).fetchone()
            if row is None:
                raise _not_found("door")
            door = {
                "id": int(row["id"]),
                "room_a": row["room_a"],
                "room_b": row["room_b"],
                "is_open": bool(row["is_open"]),
            }
            if door["is_open"] == is_open:
                # 状态没变不算范围变动，不动任何单。
                return {
                    "door": door,
                    "changed": False,
                    "scope_revision": self._revision(conn),
                    "invalidated_tickets": [],
                }
            conn.execute(
                "UPDATE doors SET is_open = ?, updated_at = ? WHERE id = ?",
                (int(is_open), utc_now(), door_id),
            )
            door["is_open"] = is_open
            if is_open:
                self._merge_components(conn, row["room_a"])
            scope = self._apply_scope_change(
                conn,
                "door_state_changed",
                {
                    "door_id": door_id,
                    "room_a": row["room_a"],
                    "room_b": row["room_b"],
                    "is_open": is_open,
                },
            )
            return {
                "door": door,
                "changed": True,
                "scope_revision": scope.revision,
                "invalidated_tickets": scope.invalidated_tickets,
            }

    def _merge_components(self, conn: sqlite3.Connection, start: str) -> list[str]:
        """开门后若片区同时含清空与待查房间，整片重置为待查。"""
        adjacency = self._open_adjacency(conn)
        component = self._component(adjacency, start)
        statuses = self._statuses(conn)
        cleared = [c for c in component if statuses.get(c) == CLEARED]
        pending = [c for c in component if statuses.get(c) == PENDING]
        if cleared and pending:
            conn.executemany(
                "UPDATE rooms SET status = ? WHERE code = ?",
                [(PENDING, code) for code in cleared],
            )
            return component
        return []

    # ------------------------------------------------------------------ #
    # 巡查单
    # ------------------------------------------------------------------ #
    def issue_ticket(self, room: str) -> dict[str, Any]:
        with self.db.write() as conn:
            if room not in self._room_codes(conn):
                raise _not_found("room")
            revision = self._revision(conn)
            adjacency = self._open_adjacency(conn)
            component = self._component(adjacency, room)
            now = utc_now()
            ticket_id = int(
                conn.execute(
                    "INSERT INTO tickets(anchor, status, issued_revision, created_at) "
                    "VALUES (?, 'open', ?, ?)",
                    (room, revision, now),
                ).lastrowid
            )
            conn.executemany(
                "INSERT INTO ticket_rooms(ticket_id, room_code) VALUES (?, ?)",
                [(ticket_id, code) for code in component],
            )
            add_event(
                conn,
                "ticket_issued",
                {"ticket_id": ticket_id, "anchor": room, "rooms": component},
            )
            return self._ticket(conn, ticket_id)

    def get_ticket(self, ticket_id: int) -> dict[str, Any]:
        with self.db.read() as conn:
            return self._ticket(conn, ticket_id)

    def _ticket(self, conn: sqlite3.Connection, ticket_id: int) -> dict[str, Any]:
        row = conn.execute(
            "SELECT id, anchor, status, issued_revision, created_at, completed_at, "
            "invalidated_at, invalid_reason FROM tickets WHERE id = ?",
            (ticket_id,),
        ).fetchone()
        if row is None:
            raise _not_found("ticket")
        statuses = self._statuses(conn)
        rooms = [
            {"code": r["room_code"], "status": statuses.get(r["room_code"], "unknown")}
            for r in conn.execute(
                "SELECT room_code FROM ticket_rooms WHERE ticket_id = ? ORDER BY room_code",
                (ticket_id,),
            )
        ]
        return {
            "id": int(row["id"]),
            "anchor": row["anchor"],
            "status": row["status"],
            "issued_revision": int(row["issued_revision"]),
            "current_revision": self._revision(conn),
            "rooms": rooms,
            "created_at": row["created_at"],
            "completed_at": row["completed_at"],
            "invalidated_at": row["invalidated_at"],
            "invalid_reason": row["invalid_reason"],
        }

    def complete_ticket(self, ticket_id: int) -> dict[str, Any]:
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT id, status FROM tickets WHERE id = ?", (ticket_id,)
            ).fetchone()
            if row is None:
                raise _not_found("ticket")
            if row["status"] == TICKET_COMPLETED:
                return self._ticket(conn, ticket_id)  # 重复确认幂等
            if row["status"] == TICKET_INVALIDATED:
                raise _conflict(
                    "ticket_invalidated",
                    "巡查期间片区范围已变动，此单作废，请按当前片区重新领单",
                )
            # 领单后没有新的范围变更入账，说明快照仍然有效。
            room_codes = [
                r["room_code"]
                for r in conn.execute(
                    "SELECT room_code FROM ticket_rooms WHERE ticket_id = ? "
                    "ORDER BY room_code",
                    (ticket_id,),
                )
            ]
            conn.executemany(
                "UPDATE rooms SET status = ? WHERE code = ?",
                [(CLEARED, code) for code in room_codes],
            )
            conn.execute(
                "UPDATE tickets SET status = 'completed', completed_at = ? WHERE id = ?",
                (utc_now(), ticket_id),
            )
            add_event(
                conn,
                "ticket_completed",
                {"ticket_id": ticket_id, "rooms": room_codes},
            )
            return self._ticket(conn, ticket_id)

    # ------------------------------------------------------------------ #
    # 剩余待巡片区 / 账目
    # ------------------------------------------------------------------ #
    def pending_regions(self) -> dict[str, Any]:
        with self.db.read() as conn:
            statuses = self._statuses(conn)
            adjacency = self._open_adjacency(conn)
            regions: list[dict[str, Any]] = []
            seen: set[str] = set()
            for code in sorted(statuses):
                if code in seen:
                    continue
                component = self._component(adjacency, code)
                seen.update(component)
                pending_rooms = [c for c in component if statuses[c] == PENDING]
                if not pending_rooms:
                    continue
                regions.append(
                    {
                        "rooms": [{"code": c, "status": statuses[c]} for c in component],
                        "pending_rooms": pending_rooms,
                        "room_count": len(component),
                    }
                )
            return {
                "scope_revision": self._revision(conn),
                "region_count": len(regions),
                "pending_room_count": sum(len(r["pending_rooms"]) for r in regions),
                "regions": regions,
            }

    def list_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT seq, kind, payload, created_at FROM events ORDER BY seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                {
                    "seq": int(r["seq"]),
                    "kind": r["kind"],
                    "payload": json.loads(r["payload"]),
                    "created_at": r["created_at"],
                }
                for r in reversed(rows)
            ]
