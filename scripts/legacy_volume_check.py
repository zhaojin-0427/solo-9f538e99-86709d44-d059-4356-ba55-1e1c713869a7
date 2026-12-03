#!/usr/bin/env python3
"""旧 SQLite 卷升级实测。

步骤：
1. 从 git HEAD 导出**改动前**的基线代码到临时目录，用基线 app 写一个真实的
   旧版 SQLite 卷（旧 schema，无 return_audit_findings 表），并造出
   「已核销、触发门尚未开」的旧单；
2. 用当前工作区的新代码（Dockerfile 同款 uvicorn 命令）打开同一个卷启动；
3. 验证旧单可查：未返巡说明 -> 开门入账 -> 查到当初原因 -> 重查缓存；
4. 重启进程（模拟 Compose 重启复用 clearance-data 卷），结论仍在。

用法：python3 scripts/legacy_volume_check.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from live_check import Server, check  # noqa: E402


def export_baseline() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="legacy-baseline-"))
    archive = subprocess.run(
        ["git", "archive", "HEAD"], cwd=str(ROOT), capture_output=True, check=True
    ).stdout
    with tarfile.open(fileobj=__import__("io").BytesIO(archive), mode="r:") as tf:
        tf.extractall(tmp)
    return tmp


def build_legacy_volume(db_path: Path, baseline_dir: Path) -> None:
    """用基线代码（旧 schema/旧规则）生成旧卷与旧单。"""
    sys.path.insert(0, str(baseline_dir))
    # 确保导入的是基线 app，而不是工作区新 app。
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    from app.db import Database as LegacyDatabase  # noqa: E402
    from app.service import DutyService as LegacyService, DoorRef  # noqa: E402

    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()

    db = LegacyDatabase(str(db_path))
    try:
        svc = LegacyService(db)
        svc.setup(
            ["101", "102", "103"],
            [
                DoorRef("101", "102", True),   # 旧卷门 id=1
                DoorRef("102", "103", False),  # 旧卷门 id=2（将来的触发门）
            ],
        )
        ticket = svc.issue_ticket("101")  # 旧单 id=1，快照 {101,102}
        svc.complete_ticket(ticket["id"])
        print(f"[setup] 基线代码已生成旧卷 {db_path}，旧单 id={ticket['id']}")
    finally:
        db.close()

    # 确认旧卷确实没有新表。
    import sqlite3

    conn = sqlite3.connect(db_path)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert "return_audit_findings" not in tables, tables
    print(f"[setup] 旧卷表集合: {sorted(tables)}（无 return_audit_findings）")


def main() -> int:
    db_path = ROOT / "data" / "legacy-volume.sqlite3"
    baseline_dir = export_baseline()
    print(f"[setup] 基线代码导出到 {baseline_dir}")
    build_legacy_volume(db_path, baseline_dir)

    port = 8125
    server = Server(db_path, port, seed="0")
    try:
        server.start()
        with httpx.Client(base_url=server.base, timeout=10) as c:
            # 新代码已自动加表；旧单 1 / 房 101 此刻尚未返巡。
            r = c.get("/api/tickets/1/return-audit", params={"room_code": "101"})
            check(r.status_code == 200, "旧卷旧单查账请求成功", r.text)
            b = r.json()
            check(b["returned"] is False, "旧单核销后尚未开门返巡", json.dumps(b, ensure_ascii=False))
            check(b["snapshot_seq"] == 3, "旧卷快照水位=3（setup/issued/completed）", str(b.get("snapshot_seq")))

            doors = c.get("/api/doors").json()
            trigger = next(d["id"] for d in doors if {d["room_a"], d["room_b"]} == {"102", "103"})
            check(trigger == 2, "旧卷触发门仍是 id=2", str(trigger))

            pr = c.patch(f"/api/doors/{trigger}", json={"is_open": True})
            check(pr.status_code == 200 and pr.json()["changed"] is True, "新代码对旧卷开门入账", pr.text)

            r = c.get("/api/tickets/1/return-audit", params={"room_code": "101"})
            check(r.status_code == 200, "旧单查明请求成功", r.text)
            cause = r.json()["cause"]
            check(r.json()["returned"] is True and r.json()["cached"] is False, "旧单首次原因现场重放得出")
            check(cause["door_id"] == 2, "旧单原因门号=2", str(cause["door_id"]))
            check(cause["event_seq"] == 4, "旧单触发入账序号=4", str(cause["event_seq"]))
            check(cause["other_side_pending_rooms"] == ["103"], "旧单开门前另一侧待巡=[103]", json.dumps(cause, ensure_ascii=False))

            rb = c.post("/api/return-audit", json={"ticket_id": 1, "room_code": "101"})
            check(rb.status_code == 200 and rb.json()["cached"] is True, "旧单重查命中新缓存")
    finally:
        server.stop()

    # 重启：模拟 docker compose restart / 容器重建后仍挂载同一 clearance-data 卷。
    server2 = Server(db_path, port + 1, seed="0")
    try:
        server2.start()
        with httpx.Client(base_url=server2.base, timeout=10) as c:
            r = c.get("/api/return-audit", params={"ticket_id": 1, "room_code": "101"})
            check(r.status_code == 200, "重启后旧单查账成功", r.text)
            b = r.json()
            check(b["cached"] is True and b["cause"]["event_seq"] == 4 and b["cause"]["door_id"] == 2,
                  "重启复用旧卷后当初原因仍在", json.dumps(b, ensure_ascii=False)[:300])
            rooms = c.get("/api/rooms").json()
            check({r["code"] for r in rooms} == {"101", "102", "103"}, "旧卷房间数据完整")
    finally:
        server2.stop()

    print("\nLEGACY VOLUME CHECK ALL PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
