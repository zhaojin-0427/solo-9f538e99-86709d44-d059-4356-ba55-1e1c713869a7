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


@dataclass(frozen=True)
class ReturnCause:
    """查明的「某单核销后某房第一次转回待巡」原因。"""

    ticket_id: int
    room_code: str
    completion_seq: int
    door_id: int
    event_seq: int
    trigger_kind: str
    batch_index: int | None
    door_room_a: str
    door_room_b: str
    triggered_at: str | None
    other_side_endpoint: str
    other_side_rooms: list[str]
    other_side_pending_rooms: list[str]


def _component_in(adjacency: dict[str, set[str]], start: str) -> list[str]:
    """开门邻接图上从 start 出发的整个连通片区（排序返回）。"""
    seen = {start}
    stack = [start]
    while stack:
        current = stack.pop()
        for neighbour in adjacency.get(current, ()):
            if neighbour not in seen:
                seen.add(neighbour)
                stack.append(neighbour)
    return sorted(seen)


def _open_adjacency(doors: dict[int, tuple[str, str, bool]]) -> dict[str, set[str]]:
    adjacency: dict[str, set[str]] = {}
    for room_a, room_b, is_open in doors.values():
        if not is_open:
            continue
        adjacency.setdefault(room_a, set()).add(room_b)
        adjacency.setdefault(room_b, set()).add(room_a)
    return adjacency


def _apply_opening_replay(
    status: dict[str, str],
    doors: dict[int, tuple[str, str, bool]],
    *,
    seq: int,
    created_at: str | None,
    kind: str,
    door_id: int,
    room_a: str,
    room_b: str,
    is_open: bool,
    batch_index: int | None,
    armed: bool,
    ticket_id: int,
    room_code: str,
    completion_seq: int,
) -> ReturnCause | None:
    """重放一次「门录入/门况变化」对房间状态的影响。

    与 ``DutyService._merge_components`` 的写入规则严格一致：开门后若连通片区
    同时含清空房与待查房，片区内清空房整片转回待巡。返回目标房在这一步首次
    被转回待巡时的原因；否则就地更新重放状态并返回 None。
    """
    # 生效前的状态与邻接：用于回答「开门前另一侧有哪些房间待巡」。
    pre_status = dict(status)
    pre_adjacency = _open_adjacency(doors)

    if not is_open:
        doors[door_id] = (room_a, room_b, False)
        return None

    # 这扇门的开门此刻生效（批量录入时按 doors 列表顺序逐扇处理）。
    doors[door_id] = (room_a, room_b, True)
    adjacency = _open_adjacency(doors)
    component = _component_in(adjacency, room_a)
    cleared = [code for code in component if status.get(code) == CLEARED]
    pending = [code for code in component if status.get(code) == PENDING]

    if cleared and pending:
        if armed and room_code in cleared:
            # 目标房正是在这扇门开门后第一次被合并回待巡。
            side_a = _component_in(pre_adjacency, room_a)
            side_b = _component_in(pre_adjacency, room_b)
            if room_code in side_a:
                other_endpoint, other_rooms = room_b, side_b
            elif room_code in side_b:
                other_endpoint, other_rooms = room_a, side_a
            else:
                # 正常拓扑下不会发生：开门后目标房必在 (room_a) 的合并片区内。
                other_endpoint, other_rooms = room_b, side_b
            return ReturnCause(
                ticket_id=ticket_id,
                room_code=room_code,
                completion_seq=completion_seq,
                door_id=door_id,
                event_seq=seq,
                trigger_kind=kind,
                batch_index=batch_index,
                door_room_a=room_a,
                door_room_b=room_b,
                triggered_at=created_at,
                other_side_endpoint=other_endpoint,
                other_side_rooms=other_rooms,
                other_side_pending_rooms=sorted(
                    code for code in other_rooms if pre_status.get(code) == PENDING
                ),
            )
        # 本次合并不涉及目标房：按真实规则把清空房翻回待巡，继续重放。
        for code in cleared:
            status[code] = PENDING
    return None


def replay_first_return(
    events: list[tuple[int, str, dict[str, Any], str | None]],
    ticket_id: int,
    room_code: str,
) -> tuple[ReturnCause | None, int | None, str | None]:
    """按入账先后重放快照内账目，定位目标房在指定单核销后首次返巡的原因。

    参数 ``events`` 已按 ``seq`` 升序、且只含查账快照水位以内的记录。
    返回 ``(原因, 该单核销序号, 快照重放末态中目标房状态)``；
    快照内尚未返巡时原因是 ``None``。
    """
    status: dict[str, str] = {}
    doors: dict[int, tuple[str, str, bool]] = {}
    armed = False
    completion_seq: int | None = None

    for seq, kind, payload, created_at in events:
        if kind == "ticket_completed":
            # 任何核销都把单内房间置为清空（重放必须全部应用，不能只看目标单）。
            if int(payload.get("ticket_id", -1)) == ticket_id:
                armed = True
                completion_seq = seq
            for code in payload.get("rooms", []):
                status[code] = CLEARED
            if armed:
                # 目标房属于该单 snapshot，核销后必为清空。
                status[room_code] = CLEARED
            continue

        if kind == "setup":
            # 批量录入：房间先全部以待查入账，门按 payload 中的录入顺序逐扇生效。
            for code in payload.get("rooms", []):
                status.setdefault(code, PENDING)
            for index, door in enumerate(payload.get("doors", [])):
                cause = _apply_opening_replay(
                    status,
                    doors,
                    seq=seq,
                    created_at=created_at,
                    kind=kind,
                    door_id=int(door["id"]),
                    room_a=str(door["room_a"]),
                    room_b=str(door["room_b"]),
                    is_open=bool(door.get("is_open")),
                    batch_index=index,
                    armed=armed,
                    ticket_id=ticket_id,
                    room_code=room_code,
                    completion_seq=completion_seq or 0,
                )
                if cause is not None:
                    return cause, completion_seq, status.get(room_code)
            continue

        if kind == "door_added":
            door = payload.get("door", {})
            cause = _apply_opening_replay(
                status,
                doors,
                seq=seq,
                created_at=created_at,
                kind=kind,
                door_id=int(door["id"]),
                room_a=str(door["room_a"]),
                room_b=str(door["room_b"]),
                is_open=bool(door.get("is_open", True)),
                batch_index=None,
                armed=armed,
                ticket_id=ticket_id,
                room_code=room_code,
                completion_seq=completion_seq or 0,
            )
            if cause is not None:
                return cause, completion_seq, status.get(room_code)
            continue

        if kind == "door_state_changed":
            cause = _apply_opening_replay(
                status,
                doors,
                seq=seq,
                created_at=created_at,
                kind=kind,
                door_id=int(payload["door_id"]),
                room_a=str(payload["room_a"]),
                room_b=str(payload["room_b"]),
                is_open=bool(payload["is_open"]),
                batch_index=None,
                armed=armed,
                ticket_id=ticket_id,
                room_code=room_code,
                completion_seq=completion_seq or 0,
            )
            if cause is not None:
                return cause, completion_seq, status.get(room_code)
            continue

        # ticket_issued 及其它账目不改变房间状态/门况。

    return None, completion_seq, status.get(room_code)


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

    # ------------------------------------------------------------------ #
    # 返巡查账：已核销单内某房核销后第一次转回待巡的开门原因
    # ------------------------------------------------------------------ #
    def audit_room_return(self, ticket_id: int, room_code: str) -> dict[str, Any]:
        """凭已核销单号 + 单内房号，查该房核销后首次返巡的开门原因。

        语义保证：
        * 单号必须存在且已核销，房号必须在该单快照内，否则按错误契约返回。
        * 已查明的结论缓存在 ``return_audit_findings``，重查同一对键直接返回
          当初原因（``cached=True``），不重扫旧账；之后再核销/开关门也不改变
          历史结论。
        * 未命中缓存时，只取「查账开始时」已入账的事件水位
          ``snapshot_seq`` 并截断重放；纯内存重放不持写锁，查账期间的门况与
          核销仍可正常入账（那些新记录不在本次结论内）。
        * 快照内尚未返巡时返回 ``status="not_returned"`` 并直接说明，且不写
          缓存，下次查询会按新水位继续查。
        """
        with self.db.read() as conn:
            ticket = conn.execute(
                "SELECT id, status FROM tickets WHERE id = ?", (ticket_id,)
            ).fetchone()
            if ticket is None:
                raise _not_found("ticket")
            in_ticket = conn.execute(
                "SELECT 1 FROM ticket_rooms WHERE ticket_id = ? AND room_code = ?",
                (ticket_id, room_code),
            ).fetchone()
            if in_ticket is None:
                raise DutyError(
                    404,
                    "room_not_in_ticket",
                    f"房号 {room_code} 不在单号 {ticket_id} 的单内房间中",
                )
            if ticket["status"] != TICKET_COMPLETED:
                raise _conflict(
                    "ticket_not_completed",
                    f"单号 {ticket_id} 尚未核销，本接口只查已核销单核销后的返巡原因",
                )
            cached = conn.execute(
                "SELECT * FROM return_audit_findings WHERE ticket_id = ? AND room_code = ?",
                (ticket_id, room_code),
            ).fetchone()

        if cached is not None:
            return self._finding_to_dict(cached, cached=True)

        # 查账开始的入账水位：只重放 seq <= snapshot_seq 的已入账记录。
        with self.db.read() as conn:
            snapshot_seq = int(
                conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
            )
            rows = conn.execute(
                "SELECT seq, kind, payload, created_at FROM events "
                "WHERE seq <= ? ORDER BY seq",
                (snapshot_seq,),
            ).fetchall()

        events = [
            (
                int(r["seq"]),
                r["kind"],
                json.loads(r["payload"]),
                r["created_at"],
            )
            for r in rows
        ]
        cause, completion_seq, snapshot_status = replay_first_return(
            events, ticket_id, room_code
        )

        if completion_seq is None:
            # 正常由本应用写入的已核销单必有 ticket_completed 账目；走到这里说明
            # 卷内账目缺失，不能凭空给原因。
            raise DutyError(
                500,
                "audit_ledger_incomplete",
                f"账目里找不到单号 {ticket_id} 的核销记录，无法查账",
            )

        if cause is None:
            return {
                "ticket_id": ticket_id,
                "room_code": room_code,
                "status": "not_returned",
                "returned": False,
                "cached": False,
                "snapshot_seq": snapshot_seq,
                "completion_seq": completion_seq,
                "room_status_at_snapshot": snapshot_status,
                "door_id": None,
                "event_seq": None,
                "other_side_pending_rooms": [],
                "cause": None,
                "message": (
                    f"截至入账序号 {snapshot_seq}（查账开始时已入账的全部记录），"
                    f"房 {room_code} 在单号 {ticket_id} 核销后尚未第一次转回待巡"
                ),
            }

        self._store_return_finding(cause, snapshot_seq)
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM return_audit_findings WHERE ticket_id = ? AND room_code = ?",
                (ticket_id, room_code),
            ).fetchone()
        return self._finding_to_dict(row, cached=False)

    def _store_return_finding(self, cause: ReturnCause, snapshot_seq: int) -> None:
        now = utc_now()
        with self.db.write() as conn:
            conn.execute(
                "INSERT INTO return_audit_findings ("
                "ticket_id, room_code, completion_seq, door_id, event_seq, trigger_kind, "
                "batch_index, door_room_a, door_room_b, triggered_at, other_side_endpoint, "
                "other_side_rooms, other_side_pending_rooms, snapshot_seq, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(ticket_id, room_code) DO NOTHING",
                (
                    cause.ticket_id,
                    cause.room_code,
                    cause.completion_seq,
                    cause.door_id,
                    cause.event_seq,
                    cause.trigger_kind,
                    cause.batch_index,
                    cause.door_room_a,
                    cause.door_room_b,
                    cause.triggered_at,
                    cause.other_side_endpoint,
                    json.dumps(cause.other_side_rooms, ensure_ascii=False),
                    json.dumps(cause.other_side_pending_rooms, ensure_ascii=False),
                    snapshot_seq,
                    now,
                ),
            )

    @staticmethod
    def _finding_to_dict(row: sqlite3.Row, *, cached: bool) -> dict[str, Any]:
        other_rooms = json.loads(row["other_side_rooms"])
        other_pending = json.loads(row["other_side_pending_rooms"])
        batch_index = row["batch_index"]
        pending_text = "、".join(other_pending) if other_pending else "无"
        return {
            "ticket_id": int(row["ticket_id"]),
            "room_code": row["room_code"],
            "status": "returned_pending",
            "returned": True,
            "cached": cached,
            "snapshot_seq": int(row["snapshot_seq"]),
            "completion_seq": int(row["completion_seq"]),
            "room_status_at_snapshot": PENDING,
            "door_id": int(row["door_id"]),
            "event_seq": int(row["event_seq"]),
            "other_side_pending_rooms": other_pending,
            "cause": {
                "door_id": int(row["door_id"]),
                "event_seq": int(row["event_seq"]),
                "trigger_kind": row["trigger_kind"],
                "batch_index": int(batch_index) if batch_index is not None else None,
                "door_room_a": row["door_room_a"],
                "door_room_b": row["door_room_b"],
                "triggered_at": row["triggered_at"],
                "other_side": {
                    "endpoint": row["other_side_endpoint"],
                    "rooms": other_rooms,
                    "pending_rooms": other_pending,
                },
                "other_side_pending_rooms": other_pending,
                "message": (
                    f"门号 {row['door_id']}（{row['door_room_a']}↔{row['door_room_b']}）"
                    f"的开门入账序号为 {row['event_seq']}；开门前另一侧"
                    f"（端点 {row['other_side_endpoint']}）待巡房间：{pending_text}"
                ),
            },
            "message": (
                f"房 {row['room_code']} 在单号 {row['ticket_id']} 核销后第一次转回待巡，"
                f"由入账序号 {row['event_seq']} 的开门引起（门号 {row['door_id']}）；"
                f"开门前另一侧待巡房间：{pending_text}"
            ),
        }
