"""返巡查账 API 与账目重放规则测试。

覆盖：
* 已核销单内房核销后第一次返巡的开门原因（门号 + 入账序号 + 开门前另一侧待巡）；
* 一笔录入多扇开门时按录入顺序取最先触发的门；
* 尚未返巡直接说明、且负结果不缓存；
* 查明后缓存：重查不重扫、后续再核销/开关门仍是当初原因；
* 查账快照水位：查账期间入账不进入本次结论，且写操作不被阻塞；
* 错误契约；旧 SQLite 卷（无新表）升级后旧单可查。
"""

from __future__ import annotations

import json
import threading
import time

import pytest

from app import service as service_module
from app.service import DutyError, DutyService, DoorRef


# ---------------------------------------------------------------------- #
# 服务层：核心查账
# ---------------------------------------------------------------------- #
def _canonical_scenario(svc: DutyService):
    """101/102 经常开门成片核销清空；103 待巡，与 102 之间门初始关闭。"""
    svc.setup(
        ["101", "102", "103"],
        [
            DoorRef("101", "102", True),
            DoorRef("102", "103", False),
        ],
    )
    ticket = svc.issue_ticket("101")
    svc.complete_ticket(ticket["id"])
    trigger_door = next(
        d["id"]
        for d in svc.list_doors()
        if {d["room_a"], d["room_b"]} == {"102", "103"}
    )
    return ticket["id"], trigger_door


def test_audit_finds_first_return_cause(service):
    ticket_id, door_id = _canonical_scenario(service)

    # 开门前：尚未返巡，直接说明。
    pending = service.audit_room_return(ticket_id, "101")
    assert pending["returned"] is False
    assert pending["status"] == "not_returned"
    assert pending["cause"] is None
    assert pending["room_status_at_snapshot"] == "cleared"
    assert pending["snapshot_seq"] == max(e["seq"] for e in service.list_events(1000))
    assert "尚未第一次转回待巡" in pending["message"]

    # 开门触发返巡。
    service.set_door_state(door_id, True)
    changed_event = [
        e for e in service.list_events(1000) if e["kind"] == "door_state_changed"
    ][-1]
    completion_event = [
        e for e in service.list_events(1000)
        if e["kind"] == "ticket_completed" and e["payload"]["ticket_id"] == ticket_id
    ][0]

    result = service.audit_room_return(ticket_id, "101")
    assert result["returned"] is True
    assert result["status"] == "returned_pending"
    assert result["cached"] is False
    assert result["completion_seq"] == completion_event["seq"]

    cause = result["cause"]
    assert cause["door_id"] == door_id
    assert cause["event_seq"] == changed_event["seq"]
    assert cause["trigger_kind"] == "door_state_changed"
    assert cause["batch_index"] is None
    assert cause["door_room_a"] == "102"
    assert cause["door_room_b"] == "103"
    assert cause["other_side"]["endpoint"] == "103"
    assert cause["other_side"]["rooms"] == ["103"]
    assert cause["other_side"]["pending_rooms"] == ["103"]
    assert cause["other_side_pending_rooms"] == ["103"]


def test_negative_result_is_not_cached_and_later_query_finds(service):
    ticket_id, door_id = _canonical_scenario(service)
    first = service.audit_room_return(ticket_id, "101")
    assert first["returned"] is False
    # 负结果不落缓存表。
    with service.db.read() as conn:
        count = conn.execute("SELECT COUNT(*) FROM return_audit_findings").fetchone()[0]
    assert count == 0

    service.set_door_state(door_id, True)
    found = service.audit_room_return(ticket_id, "101")
    assert found["returned"] is True
    assert found["cached"] is False

    # 再查命中缓存。
    again = service.audit_room_return(ticket_id, "101")
    assert again["cached"] is True
    assert again["cause"]["event_seq"] == found["cause"]["event_seq"]
    assert again["cause"]["door_id"] == found["cause"]["door_id"]


def test_cached_finding_survives_later_reverify_and_door_events(service):
    ticket_id, door_id = _canonical_scenario(service)
    service.set_door_state(door_id, True)
    original = service.audit_room_return(ticket_id, "101")
    original_seq = original["cause"]["event_seq"]

    # 以后再领单核销、再开关门，都不应改变当初原因。
    new_ticket = service.issue_ticket("101")
    service.complete_ticket(new_ticket["id"])
    service.set_door_state(door_id, False)
    service.set_door_state(door_id, True)
    service.add_door("101", "103", True)  # 再补一扇门（循环边，仅制造后续账目）

    rechecked = service.audit_room_return(ticket_id, "101")
    assert rechecked["cached"] is True
    assert rechecked["cause"]["event_seq"] == original_seq
    assert rechecked["cause"]["door_id"] == door_id
    assert rechecked["cause"]["other_side_pending_rooms"] == ["103"]

    # 缓存命中路径不调用重放引擎（无需重扫旧账）。
    original_replay = service_module.replay_first_return
    calls = 0

    def _boom(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("缓存命中不应重扫账目")

    service_module.replay_first_return = _boom
    try:
        cached = service.audit_room_return(ticket_id, "101")
        assert cached["cached"] is True
    finally:
        service_module.replay_first_return = original_replay
    assert calls == 0


def test_batch_multiple_open_doors_picks_first_trigger_in_entry_order(service):
    # 清-清合并的第一扇不触发；第二扇把清空片区接到待巡的 301/302，才是首触发。
    service.setup(
        ["101", "102", "201", "301", "302"],
        [
            DoorRef("101", "102", False),   # id=1
            DoorRef("301", "302", True),    # id=2
        ],
    )
    t_x = service.issue_ticket("101")
    service.complete_ticket(t_x["id"])  # 101 cleared
    t_201 = service.issue_ticket("201")
    service.complete_ticket(t_201["id"])  # 201 cleared

    batch = service.setup(
        ["401"],
        [
            DoorRef("101", "201", True),   # id=3, 录入下标 0：清+清，不触发
            DoorRef("201", "301", True),   # id=4, 录入下标 1：首触发
            DoorRef("302", "401", True),   # id=5, 录入下标 2：更晚
        ],
    )
    batch_seq = [e for e in service.list_events(1000) if e["kind"] == "setup"][-1]["seq"]
    assert [d["id"] for d in batch["doors"]] == [3, 4, 5]

    result = service.audit_room_return(t_x["id"], "101")
    cause = result["cause"]
    assert result["returned"] is True
    assert cause["door_id"] == 4
    assert cause["event_seq"] == batch_seq
    assert cause["trigger_kind"] == "setup"
    assert cause["batch_index"] == 1
    assert cause["other_side"]["endpoint"] == "301"
    assert cause["other_side"]["rooms"] == ["301", "302"]
    assert cause["other_side_pending_rooms"] == ["301", "302"]


def test_batch_first_open_door_triggers_is_index_zero(service):
    service.setup(["101"], [])
    ticket = service.issue_ticket("101")
    service.complete_ticket(ticket["id"])
    batch = service.setup(
        ["201", "202"],
        [
            DoorRef("101", "201", True),
            DoorRef("201", "202", True),
        ],
    )
    batch_seq = [e for e in service.list_events(1000) if e["kind"] == "setup"][-1]["seq"]

    result = service.audit_room_return(ticket["id"], "101")
    cause = result["cause"]
    assert cause["door_id"] == batch["doors"][0]["id"]
    assert cause["batch_index"] == 0
    assert cause["event_seq"] == batch_seq
    assert cause["other_side_pending_rooms"] == ["201"]


def test_interleaved_other_completion_changes_other_side(service):
    """候选门开门时远侧已被别的单核销清空，则不算触发；后续开门接到仍待巡房才是。"""
    service.setup(
        ["101", "301", "302", "401"],
        [
            DoorRef("301", "302", True),
            DoorRef("101", "301", False),
            DoorRef("302", "401", False),
        ],
    )
    t_x = service.issue_ticket("101")
    service.complete_ticket(t_x["id"])
    t_p = service.issue_ticket("301")
    service.complete_ticket(t_p["id"])  # 301/302 已清空

    door_a = next(
        d["id"] for d in service.list_doors()
        if {d["room_a"], d["room_b"]} == {"101", "301"}
    )
    door_b = next(
        d["id"] for d in service.list_doors()
        if {d["room_a"], d["room_b"]} == {"302", "401"}
    )
    service.set_door_state(door_a, True)  # 清-清合并，101 不返巡
    assert service.audit_room_return(t_x["id"], "101")["returned"] is False

    service.set_door_state(door_b, True)  # 接上仍待巡的 401
    result = service.audit_room_return(t_x["id"], "101")
    assert result["returned"] is True
    assert result["cause"]["door_id"] == door_b
    assert result["cause"]["other_side_pending_rooms"] == ["401"]


def test_other_side_resolves_regardless_of_door_endpoint_order(service):
    """门录入时 room_a 是待巡侧、room_b 是目标房侧，另一侧仍应算对。"""
    service.setup(
        ["101", "102", "103", "104"],
        [
            DoorRef("101", "102", True),
            DoorRef("103", "101", False),  # 触发门：room_a=103（远侧），room_b=101（目标侧）
            DoorRef("103", "104", True),
        ],
    )
    ticket = service.issue_ticket("101")
    service.complete_ticket(ticket["id"])
    trigger = next(
        d["id"] for d in service.list_doors()
        if {d["room_a"], d["room_b"]} == {"101", "103"}
    )
    service.set_door_state(trigger, True)
    cause = service.audit_room_return(ticket["id"], "101")["cause"]
    assert cause["door_id"] == trigger
    assert cause["other_side"]["endpoint"] == "103"
    assert cause["other_side"]["rooms"] == ["103", "104"]
    assert cause["other_side_pending_rooms"] == ["103", "104"]


def test_audit_error_contracts(service):
    service.setup(["101", "102"], [DoorRef("101", "102", False)])

    with pytest.raises(DutyError) as raised:
        service.audit_room_return(9999, "101")
    assert raised.value.status_code == 404
    assert raised.value.code == "ticket_not_found"

    ticket = service.issue_ticket("101")  # open，未核销
    with pytest.raises(DutyError) as raised:
        service.audit_room_return(ticket["id"], "101")
    assert raised.value.status_code == 409
    assert raised.value.code == "ticket_not_completed"

    with pytest.raises(DutyError) as raised:
        service.audit_room_return(ticket["id"], "102")
    assert raised.value.status_code == 404
    assert raised.value.code == "room_not_in_ticket"

    door_id = service.list_doors()[0]["id"]
    service.set_door_state(door_id, True)  # 作废 open 单
    with pytest.raises(DutyError) as raised:
        service.audit_room_return(ticket["id"], "101")
    assert raised.value.status_code == 409
    assert raised.value.code == "ticket_not_completed"


def test_audit_uses_snapshot_and_writes_continue_during_scan(service, monkeypatch):
    """查账重放期间（模拟慢扫描）另一线程入账开门：

    * 查账快照水位取在扫描开始前，结论不含查账期间的新记录（仍 not_returned）；
    * 查账不持写锁，期间的开门入账成功提交，账目 seq 连续。
    """
    ticket_id, door_id = _canonical_scenario(service)
    snapshot_before = max(e["seq"] for e in service.list_events(1000))

    original_replay = service_module.replay_first_return
    started = threading.Event()
    release = threading.Event()

    def slow_replay(events, tid, code):
        started.set()
        release.wait(timeout=5)  # 模拟重放耗时，期间主线程入账
        return original_replay(events, tid, code)

    monkeypatch.setattr(service_module, "replay_first_return", slow_replay)
    outcome: dict = {}

    def audit_worker():
        try:
            outcome["result"] = service.audit_room_return(ticket_id, "101")
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=audit_worker)
    thread.start()
    assert started.wait(timeout=5), "重放未启动"

    # 查账进行中，开门入账必须成功（不被查账阻塞）。
    change = service.set_door_state(door_id, True)
    assert change["changed"] is True
    write_seq = max(e["seq"] for e in service.list_events(1000))
    assert write_seq == snapshot_before + 1

    release.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert "error" not in outcome, outcome.get("error")

    # 本次查账只用开始时水位：开门事件不在快照内 -> 仍判定未返巡。
    result = outcome["result"]
    assert result["returned"] is False
    assert result["snapshot_seq"] == snapshot_before

    # 恢复真实重放后再查，能查到刚才那次开门的原因（负结果未缓存）。
    monkeypatch.undo()
    found = service.audit_room_return(ticket_id, "101")
    assert found["returned"] is True
    assert found["cause"]["door_id"] == door_id
    assert found["cause"]["event_seq"] == write_seq


# ---------------------------------------------------------------------- #
# HTTP 层
# ---------------------------------------------------------------------- #
def test_audit_endpoints_http_flow(client):
    setup = client.post(
        "/api/setup",
        json={
            "rooms": ["101", "102", "103"],
            "doors": [
                {"room_a": "101", "room_b": "102", "is_open": True},
                {"room_a": "102", "room_b": "103", "is_open": False},
            ],
        },
    )
    assert setup.status_code == 201, setup.text
    doors = client.get("/api/doors").json()
    trigger = next(d["id"] for d in doors if {d["room_a"], d["room_b"]} == {"102", "103"})

    ticket = client.post("/api/tickets", json={"room": "101"}).json()
    done = client.post(f"/api/tickets/{ticket['id']}/complete")
    assert done.status_code == 200

    # 未返巡：200 + 明确说明。
    r = client.get(f"/api/tickets/{ticket['id']}/return-audit", params={"room_code": "101"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["returned"] is False and body["status"] == "not_returned"
    assert body["cause"] is None

    # 开门。
    patch = client.patch(f"/api/doors/{trigger}", json={"is_open": True})
    assert patch.status_code == 200, patch.text
    seq = max(e["seq"] for e in client.get("/api/events").json())

    # 主端点（路径 + query）。
    r = client.get(f"/api/tickets/{ticket['id']}/return-audit", params={"room_code": "101"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["returned"] is True and body["cached"] is False
    assert body["cause"]["door_id"] == trigger
    assert body["cause"]["event_seq"] == seq
    assert body["cause"]["other_side_pending_rooms"] == ["103"]

    # query 别名与 body 版本。
    rq = client.get("/api/return-audit", params={"ticket_id": ticket["id"], "room_code": "101"})
    assert rq.status_code == 200 and rq.json()["cached"] is True
    rb = client.post("/api/return-audit", json={"ticket_id": ticket["id"], "room_code": "101"})
    assert rb.status_code == 200 and rb.json()["cached"] is True
    ra = client.get("/api/audit/room-return", params={"ticket_id": ticket["id"], "room_code": "101"})
    assert ra.status_code == 200 and ra.json()["cause"]["door_id"] == trigger
    rr = client.get(f"/api/tickets/{ticket['id']}/return-reason", params={"room_code": "101"})
    assert rr.status_code == 200 and rr.json()["cause"]["event_seq"] == seq

    # 错误契约。
    assert client.get("/api/tickets/9999/return-audit", params={"room_code": "101"}).status_code == 404
    bad_room = client.get(
        f"/api/tickets/{ticket['id']}/return-audit", params={"room_code": "999"}
    )
    assert bad_room.status_code == 404
    assert bad_room.json()["detail"]["code"] == "room_not_in_ticket"
    open_ticket = client.post("/api/tickets", json={"room": "103"}).json()
    not_done = client.get(
        f"/api/tickets/{open_ticket['id']}/return-audit", params={"room_code": "103"}
    )
    assert not_done.status_code == 409
    assert not_done.json()["detail"]["code"] == "ticket_not_completed"
    assert client.post("/api/return-audit", json={"ticket_id": 1, "room_code": ""}).status_code == 422


def test_audit_paths_in_openapi_and_docs(client):
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    for path in [
        "/api/tickets/{ticket_id}/return-audit",
        "/api/return-audit",
        "/api/audit/room-return",
    ]:
        assert path in spec["paths"], path


def test_audit_room_alias_and_flat_fields(client):
    client.post(
        "/api/setup",
        json={
            "rooms": ["101", "102", "103"],
            "doors": [
                {"room_a": "101", "room_b": "102", "is_open": True},
                {"room_a": "102", "room_b": "103", "is_open": False},
            ],
        },
    )
    ticket = client.post("/api/tickets", json={"room": "101"}).json()
    client.post(f"/api/tickets/{ticket['id']}/complete")
    trigger = next(
        d["id"] for d in client.get("/api/doors").json()
        if {d["room_a"], d["room_b"]} == {"102", "103"}
    )
    client.patch(f"/api/doors/{trigger}", json={"is_open": True})

    # 代码库原有约定的 room 参数名也能用。
    r = client.get(
        f"/api/tickets/{ticket['id']}/return-audit", params={"room": "101"}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["returned"] is True
    # 顶层平铺字段与 cause 内一致。
    assert body["door_id"] == trigger == body["cause"]["door_id"]
    assert body["event_seq"] == body["cause"]["event_seq"]
    assert body["other_side_pending_rooms"] == ["103"] == body["cause"]["other_side_pending_rooms"]

    # body 版同样接受 room 别名。
    rb = client.post("/api/return-audit", json={"ticket_id": ticket["id"], "room": "101"})
    assert rb.status_code == 200 and rb.json()["cached"] is True

    # 两个房号参数都不给 -> 422 领域错误契约。
    missing = client.get(f"/api/tickets/{ticket['id']}/return-audit")
    assert missing.status_code == 422
    missing_body = client.post("/api/return-audit", json={"ticket_id": ticket["id"]})
    assert missing_body.status_code == 422


# ---------------------------------------------------------------------- #
# 旧 SQLite 卷升级：没有 return_audit_findings 表的旧库也能查旧单
# ---------------------------------------------------------------------- #
LEGACY_SCHEMA = """
CREATE TABLE rooms (
    code       TEXT PRIMARY KEY,
    status     TEXT NOT NULL CHECK (status IN ('pending', 'cleared')),
    created_at TEXT NOT NULL
);
CREATE TABLE doors (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    room_a     TEXT NOT NULL REFERENCES rooms(code),
    room_b     TEXT NOT NULL REFERENCES rooms(code),
    is_open    INTEGER NOT NULL CHECK (is_open IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE tickets (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    anchor         TEXT NOT NULL REFERENCES rooms(code),
    status         TEXT NOT NULL CHECK (status IN ('open', 'completed', 'invalidated')),
    issued_revision INTEGER NOT NULL,
    created_at     TEXT NOT NULL,
    completed_at   TEXT,
    invalidated_at TEXT,
    invalid_reason TEXT
);
CREATE TABLE ticket_rooms (
    ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    room_code TEXT NOT NULL REFERENCES rooms(code),
    PRIMARY KEY (ticket_id, room_code)
);
CREATE TABLE events (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE scope (id INTEGER PRIMARY KEY CHECK (id = 1), revision INTEGER NOT NULL);
"""


def test_legacy_volume_with_old_orders_is_queryable_after_upgrade(tmp_path):
    import sqlite3

    db_path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript(LEGACY_SCHEMA)
    now = "2026-01-01T00:00:00+00:00"
    conn.execute("INSERT INTO scope(id, revision) VALUES (1, 1)")
    conn.executemany(
        "INSERT INTO rooms(code, status, created_at) VALUES (?, ?, ?)",
        [("101", "cleared", now), ("102", "cleared", now), ("103", "pending", now)],
    )
    conn.executemany(
        "INSERT INTO doors(id, room_a, room_b, is_open, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (1, "101", "102", 1, now, now),
            (2, "102", "103", 0, now, now),
        ],
    )
    conn.execute(
        "INSERT INTO tickets(id, anchor, status, issued_revision, created_at, completed_at) "
        "VALUES (1, '101', 'completed', 1, ?, ?)",
        (now, now),
    )
    conn.executemany(
        "INSERT INTO ticket_rooms(ticket_id, room_code) VALUES (1, ?)",
        [("101",), ("102",)],
    )
    legacy_events = [
        (
            "setup",
            {"rooms": ["101", "102", "103"], "doors": [
                {"id": 1, "room_a": "101", "room_b": "102", "is_open": True},
                {"id": 2, "room_a": "102", "room_b": "103", "is_open": False},
            ], "scope_revision": 1},
        ),
        ("ticket_issued", {"ticket_id": 1, "anchor": "101", "rooms": ["101", "102"]}),
        ("ticket_completed", {"ticket_id": 1, "rooms": ["101", "102"]}),
    ]
    for kind, payload in legacy_events:
        conn.execute(
            "INSERT INTO events(kind, payload, created_at) VALUES (?, ?, ?)",
            (kind, json.dumps(payload, ensure_ascii=False, sort_keys=True), now),
        )
    conn.commit()
    conn.close()

    # 用新代码打开旧卷：自动加表、不改旧数据。
    from app.db import Database

    db = Database(str(db_path))
    try:
        svc = DutyService(db)
        tables = {
            r[0] for r in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "return_audit_findings" in tables

        # 旧单核销后尚未开门返巡。
        before = svc.audit_room_return(1, "101")
        assert before["returned"] is False
        assert before["snapshot_seq"] == 3

        # 升级后通过新代码开门入账（沿用同一卷）。
        change = svc.set_door_state(2, True)
        assert change["changed"] is True

        result = svc.audit_room_return(1, "101")
        assert result["returned"] is True
        assert result["cause"]["door_id"] == 2
        assert result["cause"]["event_seq"] == 4
        assert result["cause"]["other_side_pending_rooms"] == ["103"]

        # 重查走新缓存。
        assert svc.audit_room_return(1, "101")["cached"] is True
    finally:
        db.close()
