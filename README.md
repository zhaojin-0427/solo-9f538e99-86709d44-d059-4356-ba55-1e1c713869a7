# 闭馆清场接口

闭馆时值班员知道哪些房间还要再走一遍。FastAPI + SQLite，接口在 `/docs` 可交互演示。

## 功能

| 角色 | 接口 | 说明 |
| --- | --- | --- |
| 录入 | `POST /api/setup` | 批量录入房间和门，房间初始 `pending`（待查） |
| 录入 | `POST /api/rooms` | 录入单个房间，body `{"code": "101"}` |
| 录入 | `POST /api/doors` | 新增一扇门，可指定 `is_open` |
| 门况 | `PATCH /api/doors/{door_id}` | 报门况（开 / 关） |
| 巡查 | `POST /api/tickets` | 报房号领单，返回当时经开门相通的整片房间 |
| 巡查 | `GET /api/tickets/{id}` | 看单详情、状态、当前范围版本 |
| 巡查 | `POST /api/tickets/{id}/complete` | 凭单号确认清空（`body` 版：`POST /api/tickets/complete`） |
| 值班员 | `GET /api/rooms/{code}` | 单间当前状态 + 开门连通片区 |
| 值班员 | `GET /api/patrol/pending` | 剩余待巡片区（按开门连通关系聚合） |
| 值班员 | `GET /api/events?limit=N` | 按入账先后看账目事件 |
| 班长 | `GET /api/tickets/{id}/return-audit?room_code=101` | **返巡查账**：凭已核销单号+单内房号，查核销后第一次转回待巡是哪次开门引起（门号、入账序号、开门前另一侧待巡房间） |

返巡查账另有等价入口：`GET /api/return-audit?ticket_id=&room_code=`、`POST /api/return-audit`（body `{"ticket_id":1,"room_code":"101"}`），以及别名 `GET /api/audit/room-return`、`GET /api/tickets/{id}/return-reason`。全部在 `/docs` 的「返巡查账」分组下可直接 Try it out。

### 规则要点

- **巡查单是快照**：单上房间 = 领单那一刻经开门相连的整个连通片区。
- **范围变动即作废**：新增房间 / 新增门 / 门开闭变化都会把 `scope_revision` 单调 +1，并作废所有未完成单。作废不可逆 —— 门开过又关回原样，旧单仍作废，必须重新领单（`POST /api/tickets` 会拿到新单号）。
- **开门合并**：开着门把「已清空」片区和「待查」片区连起来时，整片转回 `pending`。**关门不会**把房间恢复成 `cleared`。
- **并发以入账先后为准**：所有写在一个 `BEGIN IMMEDIATE` 事务内串行完成；两条上报谁先取得写事务谁先生效。若门况先入账，随后的核销返回 409；若核销先入账，随后门况照常生效。`/api/events` 的 `seq` 即入账序号。
- 同一 `is_open` 重复上报视为无变化，不作废单。核销重复提交幂等。

## 返巡查账：核销后的房间为什么又待巡

班长发现「刚核销的房间又被列为待巡」时，用已核销单号和单内房号查是**哪一次开门**把它重新合并回待巡的，好按另一侧仍待巡的房间去找对应巡查组核实。

```bash
# 以默认种子拓扑为例：101/102/201 经开门成片，领 101 的单并核销 -> 三间清空
curl -X POST localhost:8000/api/tickets -H 'content-type: application/json' -d '{"room":"101"}'
curl -X POST localhost:8000/api/tickets/1/complete

# 此时 102-103 这扇门（门号 2）还关着，103 仍待巡；开门把清空片与 103 接通
curl -X PATCH localhost:8000/api/doors/2 -H 'content-type: application/json' -d '{"is_open":true}'

# 查单号 1 内房 101 核销后第一次返巡的原因
curl 'localhost:8000/api/tickets/1/return-audit?room_code=101'
```

回包（关键字段）：

```json
{
  "ticket_id": 1,
  "room_code": "101",
  "status": "returned_pending",
  "returned": true,
  "cached": false,
  "snapshot_seq": 4,
  "completion_seq": 3,
  "cause": {
    "door_id": 2,
    "event_seq": 4,
    "trigger_kind": "door_state_changed",
    "batch_index": null,
    "door_room_a": "102",
    "door_room_b": "103",
    "other_side": {"endpoint": "103", "rooms": ["103"], "pending_rooms": ["103"]},
    "other_side_pending_rooms": ["103"],
    "message": "门号 2（102↔103）的开门入账序号为 4；开门前另一侧（端点 103）待巡房间：103"
  },
  "message": "房 101 在单号 1 核销后第一次转回待巡，由入账序号 4 的开门引起（门号 2）；开门前另一侧待巡房间：103"
}
```

查账规则（与任务要求一一对应）：

- **只认核销后的第一次**：从该单 `ticket_completed` 账目（`completion_seq`，单内房整片置 cleared）之后，按 `events.seq` 升序重放全部账目，定位第一扇使该房从 cleared 被合并回 pending 的开门。
- **回包给门号与入账序号**：`cause.door_id` 是触发门（`doors.id`），`cause.event_seq` 是触发开门那笔账的 `events.seq`；`cause.other_side_pending_rooms` 是**开门前**触发门另一侧连通片区里仍待巡的房间（由重放开门前状态得出，不是当前状态）。
- **一笔录入多扇打开的门**：一次 `POST /api/setup` 只产生一条账目（一个 `seq`），但 payload 的 `doors` 按请求/插入顺序排列；重放时逐扇按真实合并规则生效，取**录入顺序中最先触发目标房返巡的那扇**，并在 `cause.batch_index`（从 0 开始）标出它在该笔门列表中的位置。
- **还没返巡就直接说明**：快照内查不到触发开门时返回 HTTP 200、`status="not_returned"`、`returned=false`、`cause=null`，`message` 写明截止的入账序号；负结果不缓存，之后再查会按新水位重扫。
- **结论落库、重查不重扫**：查明的结论写入新表 `return_audit_findings`（主键 `(ticket_id, room_code)`）。同一单号+房号再查直接返回当初结论且 `cached=true`，不再重放旧账；以后再核销、再开关门也不会改变当初原因。
- **快照隔离、不挡入账**：每次现场查账在开始时取 `snapshot_seq = MAX(events.seq)`，只重放 `seq <= snapshot_seq` 的记录；重放是纯内存计算、不持写锁，查账期间门况上报与核销仍可正常入账并提交，只是那些新记录不在本次结论内（有确定性并发测试覆盖）。
- **沿用原 SQLite 卷、旧单可查**：新表用 `CREATE TABLE IF NOT EXISTS`  additive 迁移，`compose.yaml` 的 `clearance-data` 卷与 `/data/clearance.sqlite3` 不变；改动前产生的旧单（旧 schema、旧账目）直接可查。已用基线代码生成旧卷做过升级实测（见 `DELIVERY.md`）。
- 错误契约：单号不存在 `404 ticket_not_found`；房号不在该单快照内 `404 room_not_in_ticket`；单号未核销（open/invalidated）`409 ticket_not_completed`。

可复现实测脚本：`python3 scripts/live_check.py`（自动以 Dockerfile 同款 uvicorn 命令起服务，跑 HTTP 全流程 + 6 秒并发压测 + 重启持久化）；`python3 scripts/legacy_volume_check.py`（用 git HEAD 基线代码造旧卷再升级验证）。

## 启动

```bash
docker compose up --build
```

- 接口文档：<http://localhost:8000/docs>
- 健康检查：`GET /healthz`
- 数据文件持久化在 `clearance-data` 卷（容器内 `/data/clearance.sqlite3`）。
- 默认 `CLEARANCE_SEED_DEMO=1`：空库时自动写入一套演示拓扑（101/102/201 开门，103/202/203/301 关门）。想在空馆上从头录入可设 `CLEARANCE_SEED_DEMO=0`。

### 本地（不用 Docker）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
CLEARANCE_DB=data/clearance.sqlite3 uvicorn app.main:app --reload
```

## 演示脚本（/docs 里逐个点，或 curl）

```bash
# 1. 录入
curl -X POST localhost:8000/api/setup -H 'content-type: application/json' -d '{
  "rooms": ["101","102","103"],
  "doors": [
    {"room_a":"101","room_b":"102","is_open":true},
    {"room_a":"102","room_b":"103","is_open":false}
  ]}'

# 2. 巡查员报 101 领单 -> 单上只有 101、102
curl -X POST localhost:8000/api/tickets -H 'content-type: application/json' -d '{"room":"101"}'

# 3. 另一组报 102-103 开门 -> 上一步的单作废
curl -X PATCH localhost:8000/api/doors/2 -H 'content-type: application/json' -d '{"is_open":true}'

# 4. 拿旧单核销 -> 409 ticket_invalidated
curl -X POST localhost:8000/api/tickets/1/complete

# 5. 按当前片区重新领单、核销
curl -X POST localhost:8000/api/tickets -H 'content-type: application/json' -d '{"room":"101"}'
curl -X POST localhost:8000/api/tickets/2/complete

# 6. 看剩余待巡片区
curl localhost:8000/api/patrol/pending
```

## 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

覆盖：初始待查、片区领单、核销范围、门变动作废（含恢复原样）、开门合并清空区、关门不回滚、待巡片区聚合、错误契约、`/docs` 与 OpenAPI、并发入账顺序（30 轮线程竞争断言无半截状态）；返巡查账新增 13 项测试（首次原因字段、一笔多门按录入顺序、门端点反向、未返巡说明、缓存与后续事件不变、查账快照期间入账不阻塞、HTTP 契约与别名、旧卷升级）。

## 数据模型

- `rooms(code, status, created_at)`
- `doors(id, room_a, room_b, is_open, …)`
- `scope(id=1, revision)` —— 单调递增的范围版本
- `tickets(id, anchor, status, issued_revision, …)`
- `ticket_rooms(ticket_id, room_code)` —— 领单时的房间快照
- `events(seq, kind, payload, created_at)` —— 入账顺序账目
- `return_audit_findings(ticket_id, room_code, completion_seq, door_id, event_seq, trigger_kind, batch_index, door_room_a/b, triggered_at, other_side_endpoint/rooms/pending_rooms, snapshot_seq, created_at)` —— 返巡查账已查明结论缓存，只存「已返巡」结论，主键 `(ticket_id, room_code)`

## 已知边界

- 单进程 uvicorn；进程内锁 + `BEGIN IMMEDIATE` 保证顺序。若要多 worker，需保证只让一个进程负责写 SQLite（共享卷上的 SQLite 不适合多写者）。
- 门状态是「门」级而非「门扇」级：一扇门只有一个 `is_open`。
- 未做鉴权/操作人字段；值班员与巡查员共用同一套接口。
- 返巡查账的历史结论靠重放 `events` 账目 + 既有状态规则还原（房间状态翻转本身不单独记账），因此要求卷内 `events` 完整且由本应用写入；已查明结论缓存在 `return_audit_findings`，缓存行不随后续状态更新（这正是「查当初原因」的语义）。未返巡的负结果不缓存。
