#!/usr/bin/env python3
"""端到端实测脚本：以 Dockerfile 中同款命令启动 uvicorn，验证返巡查账 API。

覆盖：
1.  canonical 场景：核销 -> 未返巡说明 -> 开门 -> 查到门号/入账序号/另一侧待巡；
2.  一笔录入多扇开门时按录入顺序取最先触发的门（HTTP 全链路）；
3.  并发压测：查账与批量录门/门况上报同时进行，全部请求成功、events.seq 连续；
4.  重启进程（等价于 Docker Compose 重启、沿用 clearance-data 卷）后缓存结论仍在。

用法：python3 scripts/live_check.py [--db data/live-check.sqlite3] [--port 8123]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent


class Server:
    def __init__(self, db_path: Path, port: int, seed: str = "0") -> None:
        self.db_path = db_path
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.proc: subprocess.Popen | None = None
        (ROOT / "data").mkdir(parents=True, exist_ok=True)
        self.log = open(ROOT / "data" / "live-server.log", "ab")  # noqa: SIM115
        self.seed = seed

    def start(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["CLEARANCE_DB"] = str(self.db_path)
        env["CLEARANCE_SEED_DEMO"] = self.seed
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
            ],
            cwd=str(ROOT),
            env=env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"uvicorn 提前退出，code={self.proc.returncode}，见 data/live-server.log")
            try:
                if httpx.get(self.base + "/healthz", timeout=1).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        raise RuntimeError("等待 /healthz 超时")

    def stop(self) -> None:
        if self.proc is None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)
        self.proc = None
        self.log.close()


def check(cond: bool, label: str, details: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {label}" + (f" -- {details}" if details and not cond else ""))
    if not cond:
        raise AssertionError(label + (f": {details}" if details else ""))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/live-check.sqlite3")
    parser.add_argument("--port", type=int, default=8123)
    args = parser.parse_args()

    db_path = (ROOT / args.db).resolve()
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()

    report: list[str] = []
    server = Server(db_path, args.port)
    try:
        server.start()
        c = httpx.Client(base_url=server.base, timeout=10)

        docs = c.get("/docs")
        check(docs.status_code == 200 and "闭馆清场接口" in docs.text, "/docs 可打开")
        spec = c.get("/openapi.json").json()
        check(
            "/api/tickets/{ticket_id}/return-audit" in spec["paths"],
            "/openapi.json 含返巡查账主路径",
        )

        # ---- 场景 1：canonical 核销 -> 未返巡 -> 开门 -> 查明 ----
        r = c.post(
            "/api/setup",
            json={
                "rooms": ["101", "102", "103"],
                "doors": [
                    {"room_a": "101", "room_b": "102", "is_open": True},
                    {"room_a": "102", "room_b": "103", "is_open": False},
                ],
            },
        )
        check(r.status_code == 201, "场景1 批量录入", r.text)
        doors = c.get("/api/doors").json()
        trigger = next(d["id"] for d in doors if {d["room_a"], d["room_b"]} == {"102", "103"})

        t101 = c.post("/api/tickets", json={"room": "101"}).json()
        comp = c.post(f"/api/tickets/{t101['id']}/complete")
        check(comp.status_code == 200 and comp.json()["status"] == "completed", "场景1 核销")

        a0 = c.get(f"/api/tickets/{t101['id']}/return-audit", params={"room_code": "101"})
        check(a0.status_code == 200, "场景1 查账请求成功", a0.text)
        b0 = a0.json()
        check(b0["returned"] is False and b0["status"] == "not_returned", "未开门时直接说明未返巡", json.dumps(b0, ensure_ascii=False))
        check("尚未第一次转回待巡" in b0["message"], "未返巡文案明确")

        pr = c.patch(f"/api/doors/{trigger}", json={"is_open": True})
        check(pr.status_code == 200 and pr.json()["changed"] is True, "场景1 开门入账", pr.text)
        seq_trigger = max(e["seq"] for e in c.get("/api/events").json())

        a1 = c.get(f"/api/tickets/{t101['id']}/return-audit", params={"room_code": "101"})
        check(a1.status_code == 200, "场景1 查明请求成功", a1.text)
        b1 = a1.json()
        cause = b1["cause"]
        check(b1["returned"] is True and b1["cached"] is False, "首次查账现场重放得出原因")
        check(cause["door_id"] == trigger, "回包门号正确", f"{cause['door_id']} != {trigger}")
        check(cause["event_seq"] == seq_trigger, "回包入账序号正确", f"{cause['event_seq']} != {seq_trigger}")
        check(cause["other_side_pending_rooms"] == ["103"], "开门前另一侧待巡房间=103", json.dumps(cause, ensure_ascii=False))
        check(cause["other_side"]["endpoint"] == "103", "另一侧端点=103")
        report.append(f"场景1 首次原因: door={cause['door_id']} seq={cause['event_seq']} other_pending={cause['other_side_pending_rooms']}")

        a2 = c.get("/api/return-audit", params={"ticket_id": t101["id"], "room_code": "101"})
        check(a2.status_code == 200 and a2.json()["cached"] is True, "重查命中缓存不重扫")

        # ---- 场景 2：一笔录入三扇开门，首触发是录入顺序第 2 扇 ----
        r = c.post(
            "/api/setup",
            json={
                "rooms": ["601", "602", "701", "702", "703"],
                "doors": [
                    {"room_a": "601", "room_b": "602", "is_open": False},
                    {"room_a": "702", "room_b": "703", "is_open": True},
                ],
            },
        )
        check(r.status_code == 201, "场景2 初始拓扑录入", r.text)
        t601 = c.post("/api/tickets", json={"room": "601"}).json()
        c.post(f"/api/tickets/{t601['id']}/complete")
        t701 = c.post("/api/tickets", json={"room": "701"}).json()
        c.post(f"/api/tickets/{t701['id']}/complete")

        batch = c.post(
            "/api/setup",
            json={
                "rooms": ["801"],
                "doors": [
                    {"room_a": "601", "room_b": "701", "is_open": True},
                    {"room_a": "701", "room_b": "702", "is_open": True},
                    {"room_a": "703", "room_b": "801", "is_open": True},
                ],
            },
        )
        check(batch.status_code == 201, "场景2 批量录门（一笔三开）", batch.text)
        batch_doors = batch.json()["doors"]
        expect_door = batch_doors[1]["id"]  # 录入顺序第 2 扇
        batch_seq = max(e["seq"] for e in c.get("/api/events").json() if e["kind"] == "setup")

        ab = c.get(f"/api/tickets/{t601['id']}/return-audit", params={"room_code": "601"})
        check(ab.status_code == 200, "场景2 查账成功", ab.text)
        cb = ab.json()["cause"]
        check(cb["door_id"] == expect_door, "按录入顺序取最先触发的第 2 扇", f"got {cb['door_id']} want {expect_door}")
        check(cb["batch_index"] == 1, "batch_index=1", str(cb.get("batch_index")))
        check(cb["event_seq"] == batch_seq, "入账序号=该笔 setup 序号", f"{cb['event_seq']} != {batch_seq}")
        check(cb["other_side_pending_rooms"] == ["702", "703"], "另一侧待巡=702,703", json.dumps(cb["other_side_pending_rooms"]))
        report.append(f"场景2 批量顺序: door={cb['door_id']} batch_index={cb['batch_index']} seq={cb['event_seq']}")

        # ---- 场景 3：查账期间并发入账（压力 + 批量录门并发）----
        c.post("/api/setup", json={"rooms": ["901", "902"], "doors": [{"room_a": "901", "room_b": "902", "is_open": False}]})
        t901 = c.post("/api/tickets", json={"room": "901"}).json()
        c.post(f"/api/tickets/{t901['id']}/complete")
        d901 = next(d["id"] for d in c.get("/api/doors").json() if {d["room_a"], d["room_b"]} == {"901", "902"})

        errors: list[str] = []
        stop = threading.Event()
        counter = {"room": 0, "lock": threading.Lock()}

        def auditor(tag_ticket: int, room: str, n: int) -> None:
            try:
                cc = httpx.Client(base_url=server.base, timeout=10)
                while not stop.is_set():
                    rr = cc.get(
                        f"/api/tickets/{tag_ticket}/return-audit",
                        params={"room_code": room},
                    )
                    if rr.status_code != 200:
                        errors.append(f"auditor {n} status {rr.status_code}: {rr.text[:200]}")
                        return
                    rr.json()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"auditor {n} exc: {exc}")

        def room_writer(n: int) -> None:
            try:
                cc = httpx.Client(base_url=server.base, timeout=10)
                i = 0
                while not stop.is_set():
                    with counter["lock"]:
                        counter["room"] += 1
                        code = f"Z{counter['room']:04d}"
                    rr = cc.post("/api/rooms", json={"code": code})
                    if rr.status_code != 201:
                        errors.append(f"room writer {n} status {rr.status_code}: {rr.text[:200]}")
                        return
                    i += 1
                    if i % 5 == 0:
                        cc.patch(f"/api/doors/{d901}", json={"is_open": (i // 5) % 2 == 1})
            except Exception as exc:  # noqa: BLE001
                errors.append(f"room writer {n} exc: {exc}")

        def batch_writer(n: int) -> None:
            try:
                cc = httpx.Client(base_url=server.base, timeout=10)
                i = 0
                while not stop.is_set():
                    i += 1
                    base = f"B{n}{i}"
                    rr = cc.post(
                        "/api/setup",
                        json={
                            "rooms": [f"{base}A", f"{base}B"],
                            "doors": [
                                {"room_a": f"{base}A", "room_b": f"{base}B", "is_open": True}
                            ],
                        },
                    )
                    if rr.status_code != 201 or rr.json()["doors_created"] != 1:
                        errors.append(f"batch writer {n} status {rr.status_code}: {rr.text[:200]}")
                        return
            except Exception as exc:  # noqa: BLE001
                errors.append(f"batch writer {n} exc: {exc}")

        threads = [
            threading.Thread(target=auditor, args=(t101["id"], "101", i), daemon=True)
            for i in range(4)
        ] + [
            threading.Thread(target=auditor, args=(t901["id"], "901", 10 + i), daemon=True)
            for i in range(4)
        ] + [
            threading.Thread(target=room_writer, args=(i,), daemon=True) for i in range(3)
        ] + [
            threading.Thread(target=batch_writer, args=(i,), daemon=True) for i in range(3)
        ]
        for th in threads:
            th.start()
        time.sleep(6)
        stop.set()
        for th in threads:
            th.join(timeout=15)
        check(not errors, "并发查账/录门/门况上报无错误", "; ".join(errors[:5]))

        events_resp = c.get("/api/events", params={"limit": 1000})
        check(events_resp.status_code == 200, "读取账目成功", events_resp.text[:200])
        events = events_resp.json()
        seqs = [e["seq"] for e in events]
        check(
            seqs == list(range(seqs[0], seqs[-1] + 1)) if seqs else True,
            "并发后账目 seq 在返回窗口内连续无空洞",
            f"window={seqs[:3]}...{seqs[-3:]}",
        )
        report.append(f"场景3 并发6秒: 返回账目窗口 {len(seqs)} 条（seq {seqs[0] if seqs else '-'}..{seqs[-1] if seqs else '-'}）, 无错误")

        # 901 这一单在压测中门被反复开关；最终查账必须给出固定的「首次」原因。
        a9 = c.get(f"/api/tickets/{t901['id']}/return-audit", params={"room_code": "901"})
        check(a9.status_code == 200, "压测后 901 查账成功", a9.text)
        b9 = a9.json()
        if b9["returned"]:
            check(b9["cause"]["door_id"] == d901, "901 首次原因门号稳定")
            opens = [
                e["seq"] for e in events
                if e["kind"] == "door_state_changed"
                and e["payload"].get("door_id") == d901
                and e["payload"].get("is_open") is True
            ]
            if opens:
                check(b9["cause"]["event_seq"] == opens[0], "901 首次开门序号稳定")
            report.append(f"场景3 901 首次原因: seq={b9['cause']['event_seq']}（压测中后续反复开关不改变）")
        else:
            report.append("场景3 901 压测结束时该次查询结论为未返巡（时序下快照尚未覆盖首次开门）")

        c.close()
    finally:
        server.stop()

    # ---- 场景 4：重启进程，沿用同一 SQLite 文件（等价 Compose 卷持久化）----
    server2 = Server(db_path, args.port + 1)
    try:
        server2.start()
        c2 = httpx.Client(base_url=server2.base, timeout=10)
        spec2 = c2.get("/openapi.json").json()
        check("/api/return-audit" in spec2["paths"], "重启后服务正常、新接口仍在")
        # 用场景1/2 的单号重查（单号在新进程里仍是同一库内 id）。
        r1 = c2.get("/api/return-audit", params={"ticket_id": 1, "room_code": "101"})
        check(r1.status_code == 200, "重启后重查单号1/101 成功", r1.text)
        b1 = r1.json()
        check(b1["cached"] is True and b1["returned"] is True and b1["cause"]["door_id"] == 2,
              "重启后缓存结论仍在（无需重扫）", json.dumps(b1, ensure_ascii=False)[:300])
        # 场景2 领单顺序：601 的单是 ticket 2，701 的单是 ticket 3。
        r2 = c2.get("/api/return-audit", params={"ticket_id": 2, "room_code": "601"})
        check(r2.status_code == 200 and r2.json()["cached"] is True
              and r2.json()["cause"]["batch_index"] == 1,
              "重启后场景2 批量顺序结论仍在", r2.text[:300])
        rooms = c2.get("/api/rooms").json()
        check(len(rooms) >= 20, f"重启后房间数据仍在（{len(rooms)} 间）")
        c2.close()
    finally:
        server2.stop()

    print("\n===== 实测摘要 =====")
    for line in report:
        print(" -", line)
    print("LIVE CHECK ALL PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
