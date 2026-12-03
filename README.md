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

### 规则要点

- **巡查单是快照**：单上房间 = 领单那一刻经开门相连的整个连通片区。
- **范围变动即作废**：新增房间 / 新增门 / 门开闭变化都会把 `scope_revision` 单调 +1，并作废所有未完成单。作废不可逆 —— 门开过又关回原样，旧单仍作废，必须重新领单（`POST /api/tickets` 会拿到新单号）。
- **开门合并**：开着门把「已清空」片区和「待查」片区连起来时，整片转回 `pending`。**关门不会**把房间恢复成 `cleared`。
- **并发以入账先后为准**：所有写在一个 `BEGIN IMMEDIATE` 事务内串行完成；两条上报谁先取得写事务谁先生效。若门况先入账，随后的核销返回 409；若核销先入账，随后门况照常生效。`/api/events` 的 `seq` 即入账序号。
- **批录只扫一次全馆**：`POST /api/setup` 把「请求自身校验 + 现状预读」放在写事务之外的准备段，巡查组在准备段仍可正常报门、领单、核销（包括本批涉及的已有房间）；进入写事务后所有门一次性落库，连通与返巡只做**固定次数的全馆扫描**（房间状态一次、开门边一次），扫描次数不随批内门数增长。
- **入账时按当时状态定返巡**：批内多扇开门连成的片区，只要含待查房就整片转 `pending`（纯清空片区不动）。返巡以写事务内读到的当时门况与房间状态为准，因此准备段内完成的核销即使没改变范围版本也会计入。
- **整批原子退回**：准备段内若本批拟新增的房号或门被别人先录入，入账核对时按原冲突规则（`room_exists` / `door_exists` 等）整批回滚，其他已入账上报保留，失败批次不推进范围版本。
- 同一 `is_open` 重复上报视为无变化，不作废单。核销重复提交幂等。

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

覆盖：初始待查、片区领单、核销范围、门变动作废（含恢复原样）、开门合并清空区、关门不回滚、待巡片区聚合、错误契约、`/docs` 与 OpenAPI、并发入账顺序（30 轮线程竞争断言无半截状态）；批录优化另见 `tests/test_batch.py`：全馆扫描次数不随批内门数增长、整片转待查、准备段内巡查上报（含不改版本的核销）入账时计入、冲突整批退回且保留他人上报、多线程并发账目连续。

## 数据模型

- `rooms(code, status, created_at)`
- `doors(id, room_a, room_b, is_open, …)`
- `scope(id=1, revision)` —— 单调递增的范围版本
- `tickets(id, anchor, status, issued_revision, …)`
- `ticket_rooms(ticket_id, room_code)` —— 领单时的房间快照
- `events(seq, kind, payload, created_at)` —— 入账顺序账目

## 已知边界

- 单进程 uvicorn；进程内锁 + `BEGIN IMMEDIATE` 保证顺序。若要多 worker，需保证只让一个进程负责写 SQLite（共享卷上的 SQLite 不适合多写者）。
- 门状态是「门」级而非「门扇」级：一扇门只有一个 `is_open`。
- 未做鉴权/操作人字段；值班员与巡查员共用同一套接口。
