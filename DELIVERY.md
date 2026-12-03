# 交付报告：核销后房间返巡原因查账 API

日期：2026-12-03　分支：main（工作区改动，未提交 git）

## 1. 需求对照

任务要求：加一个 API，凭**已核销单号**和**单内房号**，查该房核销后**第一次转回待巡**的原因；回包给**门号**和**入账序号**，并列出**开门前另一侧有哪些房间待巡**；一笔录入多扇打开的门时按**录入顺序**取最先触发的那扇；还没返巡要**直接说明**；以后再核销/开关门仍查得到**当初原因**；沿用原 SQLite 卷、旧单可查；每次查询只用**查账开始时已入账**的记录，查账期间门况/核销仍能入账；查明后重查同一对键**无需重扫旧账**；Docker Compose 启动、/docs 演示；交付前复测批量录门与查账期间入账。

逐条落地情况：

| 要求 | 实现 | 验证 |
| --- | --- | --- |
| 凭已核销单号+单内房号查首次返巡原因 | `GET /api/tickets/{ticket_id}/return-audit?room_code=`（另有 3 个等价入口）；校验单存在、房在 `ticket_rooms` 内、单状态为 `completed` | 单测 + HTTP 实测 |
| 回包门号、入账序号 | `cause.door_id`（`doors.id`）、`cause.event_seq`（触发账目的 `events.seq`），并在响应顶层平铺 `door_id`/`event_seq` | 断言与 `/api/events` 中 seq 一致 |
| 开门前另一侧待巡房间 | 重放触发门生效**前**的状态与邻接，取目标房对侧连通片区中 `status=pending` 的房间，返回 `cause.other_side.pending_rooms` 与顶层 `other_side_pending_rooms` | 103、702/703、401 等场景 |
| 一笔多门按录入顺序取最先触发 | `setup` 账目内 `doors` 按 payload 顺序逐扇重放合并，返回首个触发门及 `batch_index`（从 0 起）；同一笔账只有一个 `seq` | 「第 2 扇才触发」「第 1 扇即触发」两个用例 + HTTP 实测 |
| 尚未返巡直接说明 | HTTP 200 `status="not_returned"`、`returned=false`、`cause=null`、中文 `message` 带快照水位 | 单测 + 实测场景 1 开门前回包 |
| 以后再核销/开关门仍查得到当初原因 | 查明结论写入新表 `return_audit_findings`，键 `(ticket_id, room_code)`；重查直接返回缓存（`cached=true`），不重放 | 缓存存活测试（含后续领单核销、门反复开关、新增门） |
| 重查无需重扫旧账 | 缓存命中路径不调用重放引擎（测试中把重放函数替换成「被调用即失败」来证明） | `test_cached_finding_survives...` |
| 沿用原 SQLite 卷、旧单可查 | 只新增 `CREATE TABLE IF NOT EXISTS return_audit_findings`，不改旧表；`compose.yaml` 卷 `clearance-data:/data` 与 `CLEARANCE_DB=/data/clearance.sqlite3` 不变 | 用 git HEAD 基线代码真实造旧卷（无新表）→ 新代码启动查旧单 → 全过 |
| 查账只用开始时已入账记录 | 现场查账先取 `snapshot_seq=MAX(events.seq)`，只重放 `seq<=snapshot_seq`；取账后在纯内存重放，不持数据库锁 | 确定性并发测试（慢重放期间入账，结论不含新记录、写入成功）+ 6 秒 HTTP 并发压测 |
| 查账期间门况和核销仍能入账 | 重放不持 `Database` 的 RLock/写事务；缓存写入才走短写事务；原有 `BEGIN IMMEDIATE` 串行化不变 | 快照并发测试 + 33 项 live 检查中「并发查账/录门/门况上报无错误」 |
| Docker Compose 启动、/docs 演示 | 镜像/Dockerfile/compose 无需改动即可带上新接口；OpenAPI 已含新路径，/docs 可见「返巡查账」分组 | 见第 5 节「Docker 说明」（本沙箱无 Docker 运行时，未能在此执行 compose） |

## 2. 做成的功能

### 2.1 新 API（均在 `/docs` 的「返巡查账」分组）

- 主入口：`GET /api/tickets/{ticket_id}/return-audit?room_code=101`
  - `room_code` 也接受代码库原有约定的参数名 `room`。
- 等价入口：
  - `GET /api/return-audit?ticket_id=1&room_code=101`（`/api/audit/room-return` 为别名）
  - `POST /api/return-audit`，body：`{"ticket_id": 1, "room_code": "101"}`（`room` 可代替 `room_code`）
  - `GET /api/tickets/{ticket_id}/return-reason?room_code=101`
- 成功（已查明）回包示例（种子拓扑实测，单号 1 内房 101，开门号 2）：

```json
{
  "ticket_id": 1,
  "room_code": "101",
  "status": "returned_pending",
  "returned": true,
  "cached": false,
  "snapshot_seq": 4,
  "completion_seq": 3,
  "room_status_at_snapshot": "pending",
  "door_id": 2,
  "event_seq": 4,
  "other_side_pending_rooms": ["103"],
  "cause": {
    "door_id": 2,
    "event_seq": 4,
    "trigger_kind": "door_state_changed",
    "batch_index": null,
    "door_room_a": "102",
    "door_room_b": "103",
    "triggered_at": "2026-12-03T06:07:01.791520+00:00",
    "other_side": {"endpoint": "103", "rooms": ["103"], "pending_rooms": ["103"]},
    "other_side_pending_rooms": ["103"],
    "message": "门号 2（102↔103）的开门入账序号为 4；开门前另一侧（端点 103）待巡房间：103"
  },
  "message": "房 101 在单号 1 核销后第一次转回待巡，由入账序号 4 的开门引起（门号 2）；开门前另一侧待巡房间：103"
}
```

- 尚未返巡：HTTP 200，`status="not_returned"`、`returned=false`、`cause=null`，`message` 形如「截至入账序号 3（查账开始时已入账的全部记录），房 101 在单号 1 核销后尚未第一次转回待巡」。
- 错误契约（沿用原有 `{"detail":{"code","message"}}`）：
  - `404 ticket_not_found`：单号不存在；
  - `404 room_not_in_ticket`：房号不在该单 `ticket_rooms` 快照内；
  - `409 ticket_not_completed`：单号是 open/invalidated（不是已核销单）；
  - `422 missing_room` / FastAPI 参数校验 422：缺房号或参数非法。

### 2.2 实现机制

1. **账目重放还原历史**（`app/service.py` 新增 `replay_first_return` / `_apply_opening_replay`）：房间状态翻转本身不单独记账，因此从 `events.seq=1` 起重放：`setup` 先把本批房间置 pending，再按 payload 中门的顺序逐扇生效（开 门即执行与线上 `_merge_components` 相同的「同片含 cleared+pending 则 cleared 整片转 pending」规则）；`door_added`、`door_state_changed` 同理；所有 `ticket_completed` 都把其单内房间置 cleared（不只目标单，保证中间穿插的其他核销被正确还原）。
2. **首次触发判定**：遇到目标单的 `ticket_completed` 后「布防」；之后每次开门合并中目标房出现在被翻转的 cleared 集合里，即定为首次原因。触发门生效前的状态/邻接单独留存，用于计算「另一侧」：以目标房在开门前所属侧为基准，取门另一端点在**不含该触发门**的开放邻接中的连通片区，其中 `pending` 房间即答案。
3. **快照水位**：现场查账在一个读块内取 `MAX(seq)` 并一次性取齐 `seq<=水位` 的账目；重放与锁分离，查账不阻塞写入。
4. **结论缓存**（`app/db.py` 新表 `return_audit_findings`）：仅缓存已查明结论，`INSERT ... ON CONFLICT DO NOTHING` 兼容并发首查；负结果不落表，后续查询按新水位继续。缓存行即「当初原因」的不可变凭证。
5. **零破坏迁移**：新表随 `Database` 启动 `CREATE TABLE IF NOT EXISTS` 自动建立；旧表、旧卷、旧事件均不改动。

## 3. 改动文件清单

| 文件 | 改动 |
| --- | --- |
| `app/db.py` | SCHEMA 新增 `return_audit_findings` 表（+23 行，纯新增） |
| `app/service.py` | 新增 `ReturnCause`、重放引擎与 `audit_room_return`/缓存读写/响应组装（约 +390 行，未改原有写路径） |
| `app/main.py` | 新增 `ReturnAuditIn/Out`、`OtherSideOut`、`ReturnCauseOut` 模型与 5 个路由（主端点 + 别名），更新 /docs 描述 |
| `tests/test_return_audit.py` | 新增 13 个测试（约 585 行） |
| `scripts/live_check.py` | 新增端到端实测脚本（uvicorn 子进程 + httpx，33 项检查 + 6 秒并发压测 + 重启持久化） |
| `scripts/legacy_volume_check.py` | 新增旧卷升级实测脚本（从 git HEAD 导出基线代码造旧卷，再用新代码验证） |
| `README.md` | 功能表、「返巡查账」专章（含 curl/回包/规则）、测试与数据模型、已知边界更新 |
| `DELIVERY.md` | 本报告 |

`Dockerfile`、`compose.yaml`、`requirements*.txt`、原有 `app` 业务代码与既有 24 个测试均未改动；新接口对原有行为零侵入（全量旧测试保持通过）。

## 4. 复测结果（均在本工作区实际执行）

环境：Linux 容器（无 Docker 运行时、无 root、无 user namespace）；Python 3.11.2，用户态安装 `fastapi==0.115.6 / pydantic 2.14.4 / uvicorn 0.34.0 / pytest 8.3.4 / httpx 0.28.1`（与 `requirements*.txt` 钉版一致）。

### 4.1 全量测试

```
$ python3 -m pytest -q
37 passed, 1 warning in 1.03s
```

即原有 24 个测试全部保持通过，新增 13 个全部通过。新增覆盖：

-  canonical 场景字段级断言（门号=触发门 id、`event_seq`=对应 `door_state_changed` 的 seq、`completion_seq`、另一侧 `["103"]`）；
- 未返巡返回 + 负结果不缓存 + 再次开门后可查到；
- 缓存命中且后续「重新领单核销 → 门关→开 → 新增门」后仍是原 seq/门；并用 monkeypatch 证明缓存路径不调用重放；
- 一笔三开、首扇不触发时取录入下标 1 的门（`batch_index=1`，另一侧 702/703）；首扇即触发时 `batch_index=0`；
- 中间穿插其他单核销清空远侧时，候选开门不触发、下一扇才触发；
- 错误契约 404/409/422；
- **快照期间入账**：monkeypatch 让重放休眠，另一线程在重放期间开门入账成功，查账结论仍停在开始时水位（`not_returned`、`snapshot_seq`=开门前序号），恢复后重查得到该次开门；
- HTTP 全流程、5 个路由/别名、`room` 参数别名、顶层平铺字段、OpenAPI//docs 可达；
- **旧卷升级**：内联旧 schema 造库 + 原始账目 → 新 `Database` 自动建表 → 旧单查账、开门、查明、缓存全链路。

### 4.2 批量录门 + 查账期间入账（真实 HTTP 复测脚本）

```
$ python3 scripts/live_check.py
...
[PASS] 场景2 批量录门（一笔三开）
[PASS] 按录入顺序取最先触发的第 2 扇      # door=6, batch_index=1, seq=10
[PASS] 入账序号=该笔 setup 序号
[PASS] 另一侧待巡=702,703
[PASS] 并发查账/录门/门况上报无错误
[PASS] 并发后账目 seq 在返回窗口内连续无空洞
[PASS] 压测后 901 首次原因门号稳定
[PASS] 901 首次开门序号稳定              # 首次 seq=33，压测中后续反复开关不改变
[PASS] 重启后缓存结论仍在（无需重扫）
[PASS] 重启后场景2 批量顺序结论仍在
===== 实测摘要 =====
 - 场景1 首次原因: door=2 seq=4 other_pending=['103']
 - 场景2 批量顺序: door=6 batch_index=1 seq=10
 - 场景3 并发6秒: 返回账目窗口 933 条（seq 1..933）, 无错误
 - 场景3 901 首次原因: seq=33（压测中后续反复开关不改变）
LIVE CHECK ALL PASSED
```

脚本以 Dockerfile 中**同款命令** `python -m uvicorn app.main:app --host 127.0.0.1 --port <port>`（容器内为 `0.0.0.0:8000`）启动真实服务；并发阶段为 8 个查账线程 + 3 个单间录入线程 + 3 个批量录门线程持续 6 秒，期间产生 933 条账目、约 1387 个房间，全部请求无错误，账目序号窗口连续；随后终止并重启进程、复用同一 SQLite 文件，缓存结论与批量顺序结论均仍在（等价于 Compose 重启复用 `clearance-data` 卷）。

### 4.3 旧 SQLite 卷（基线代码造卷 → 新代码查旧单）

```
$ python3 scripts/legacy_volume_check.py
[setup] 基线代码导出到 /tmp/legacy-baseline-*（git archive HEAD）
[setup] 旧卷表集合: ['doors','events','rooms','scope','sqlite_sequence','ticket_rooms','tickets']（无 return_audit_findings）
[PASS] 旧卷旧单查账请求成功
[PASS] 旧单核销后尚未开门返巡  snapshot_seq=3
[PASS] 新代码对旧卷开门入账
[PASS] 旧单原因门号=2  event_seq=4  开门前另一侧待巡=[103]
[PASS] 旧单重查命中新缓存
[PASS] 重启复用旧卷后当初原因仍在
[PASS] 旧卷房间数据完整
LEGACY VOLUME CHECK ALL PASSED
```

### 4.4 /docs 演示（Compose 默认种子拓扑，seed=1）

用与 `compose.yaml` 相同的环境变量（`CLEARANCE_SEED_DEMO=1`、DB 指向数据文件）启动服务，`GET /docs` 返回 200；按班长场景走完种子拓扑（101 领单快照 `[101,102,201]` → 核销 → 开 102↔103 门号 2），查账回包即第 2.1 节 JSON：门号 2、入账序号 4、开门前另一侧待巡 `["103"]`；再次 POST 查账 `cached=true`。

### 4.5 Compose 配置核对

`compose.yaml` 经 YAML 解析通过：服务 `clearance` 构建 `.`、镜像 `clearance-api:local`、端口 `8000:8000`、环境 `CLEARANCE_DB=/data/clearance.sqlite3` + `CLEARANCE_SEED_DEMO=1`、卷 `clearance-data:/data`、healthcheck 指向 `/healthz`；`Dockerfile` 关键指令（`python:3.12-slim`、先装 `requirements.txt`、`COPY app ./app`、CMD uvicorn）核对无误。新表在容器启动时由应用自动创建，卷与数据路径不变。

## 5. Docker Compose 启动与 /docs 演示（在有 Docker 的环境执行）

```bash
cd /workspace
docker compose up --build        # 首次构建并启动；数据持久化在 clearance-data 卷
# 浏览器打开 http://localhost:8000/docs
# 在「返巡查账」分组：
#   1. POST /api/setup 或直接用默认种子数据（compose 默认 SEED_DEMO=1）
#   2. POST /api/tickets {"room":"101"}
#   3. POST /api/tickets/1/complete
#   4. PATCH /api/doors/2 {"is_open": true}
#   5. GET /api/tickets/1/return-audit?room_code=101   -> 门号 2 / seq 4 / 另一侧 ["103"]
```

复测脚本（容器外或宿主机 Python 环境，需 `pip install -r requirements-dev.txt`）：

```bash
python3 scripts/live_check.py
python3 scripts/legacy_volume_check.py
pytest -q
```

**本沙箱限制（如实说明）**：当前执行环境没有 `docker`/`docker compose`/`dockerd` 二进制与 `/var/run/docker.sock`，无 root（`sudo` 不存在、`CapEff=0`）且 user namespace 不可用（`unshare -Ur` 被拒），因此**无法在此容器内实际执行 `docker compose up`**。已用 Dockerfile 的同款 uvicorn 启动命令、相同依赖钉版与相同环境变量/数据文件语义完成全部功能与并发实测；Compose/Dockerfile 仅做了静态核对。Compose 实跑与 /docs 的浏览器点击建议在交付目标环境按上面命令复验（预期一次通过；应用自身有 `/healthz` 健康检查）。

## 6. 待补事项 / 已知边界

1. **Docker Compose 实跑待目标环境复验**：本沙箱无容器运行时；代码与配置已就绪，`docker compose up --build` 后应直接可用（本地已用等价 uvicorn 进程验证）。
2. **Python 版本差异**：本地实测为 Python 3.11.2（用户态 pip 安装），镜像为 `python:3.12-slim`；所有新代码带 `from __future__ import annotations`，未使用 3.12 独有语法，依赖钉版相同；未在 3.12 解释器上实跑。
3. **缓存语义是「只增的历史结论」**：`return_audit_findings` 一经写入不随后续状态更新（这是「查当初原因」的要求）；若未来允许人工篡改/清理 `events` 账目，缓存与重放结论都需要额外的审计治理，当前不支持。
4. **负结果不缓存**：尚未返巡的查询每次按最新快照重扫（首次查账会从 seq 1 重放全量账目；当前演示/馆内规模下为毫秒级，实测 933 条账目并发压测无压力）。超大账目量下可再做「按目标单核销 seq 起点」的增量重放或物化状态，当前未做。
5. 沿用原系统边界：单进程 uvicorn + 进程内锁；多 worker 共享 SQLite 写不被支持；无鉴权/操作人字段；门为「门级」状态。
6. **Git 状态说明**：会话开始时该仓库索引中基线文件处于 `D`（暂存删除）而工作区文件为未跟踪（平台归档的特殊状态）；本次所有修改都在工作区，**未执行 git commit**（用户未要求）。交付时如需提交，建议先 `git add -A` 再提交；提交信息可含本次功能。
7. 验证产生的本地 `data/` 临时库与日志已清理（均在 `.gitignore` 覆盖范围内或可由脚本重建）；`scripts/` 两个复测脚本保留在仓库中以便复验。
