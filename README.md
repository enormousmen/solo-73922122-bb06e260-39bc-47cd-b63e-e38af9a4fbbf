# Edge Tile Index —— 边缘瓦片摘要索引服务

按 `z/x/y` 查询瓦片文件摘要的边缘服务。FastAPI 实现，索引落盘、追加式分段，
支持值班员两阶段合并相邻段。另有**临时图层**：道路改线等应急期间临时换几张
瓦片、给封闭格留白，默认停用，停用与否都不改写底图段。

## 核心语义

- **追加式段**：每次发布（`POST /tiles/publish`）或撤下（`POST /tiles/unpublish`）
  一批瓦片，都会追加一个新的索引段文件，随后原子改写 `manifest.json`（临时文件
  + `os.replace` + fsync）。
- **最后一次操作为准**：查询按在用段从新到旧解析坐标，命中即返回；最后一笔是
  撤下则返回 404。
- **两阶段合并**：`prepare` 把一段**相邻**段压成一个合并文件（每坐标只留这些段里
  的最后一笔），`commit` 原子换段并回收被替换的文件。底图与临时图层各自独立合并。
- **撤下标记（tombstone）规则（底图）**：合并范围内某坐标最后一笔是撤下时，**仅当
  更早的未合并在用段仍含该坐标**才保留撤下标记；否则该坐标在合并段中彻底消失。
- **暂停合并**：`pause_before_swap=true` 时合并停在换段前（状态 `PREPARED`），期间
  照常追加新段；`commit` 后这些新段排在合并段之后，**仍然优先**。
- **失败安全**：合并文件写盘失败或 manifest 换段失败时，合并标记为 `FAILED`，
  查询继续走原段，磁盘上不少任何一个原段文件。
- **回收**：合并 `commit` 成功后删除被替换的段文件；重启时清理 manifest 未引用的
  孤儿文件。

## 临时图层（overlay）

值班员在道路改线期间临时换瓦片、给已封闭路段留白。图层**默认停用**。

- **独立段链**：临时图层有自己的段号序列和文件（`segments/ovl-NNNNNN.jsonl`），
  和底图（`segments/seg-NNNNNN.jsonl`）互不影响；两层都能用 `POST /merges` 合并
  （`layer` 字段选择）。
- **三种操作**：
  - `POST /overlay/tiles/publish` 发布临时摘要；
  - `POST /overlay/tiles/blank` 留白（返回 404，详情 `tile is blanked in overlay`）；
  - `POST /overlay/tiles/revoke` 撤销覆盖，该坐标回落到最新底图。
- **启用时的查询顺序**：先查临时图层，命中摘要返回临时摘要，命中留白返回 404；
  **未覆盖或已撤销覆盖**的坐标继续读最新底图（每次查询实时解析，底图新发布的
  瓦片立即可见）。临时图层停用时完全跳过，全部按最新底图查询。
- **留白与合并**：临时图层合并时，留白**无条件保留**——即使底图当前还没有该坐标，
  合并段里的留白也会继续生效，之后底图补发该格仍被留白盖住。撤销标记只有在更早
  的未合并临时段仍含该坐标时才保留（否则合并后丢弃，效果等同回落底图）。
- **开关持久化**：`GET/PUT /overlay` 读写开关。`PUT` 先把状态原子写入
  `overlay-state.json`（fsync + `os.replace`），成功后才在内存生效；重启沿用上次
  成功保存的状态。**保存失败返回 500，继续按原状态供图**（内存与磁盘都保持原样）。
  启停只写这一个状态文件，**不改写任何瓦片段**。
- **旧卷迁移**：`version: 1` 的旧 manifest 里所有段归入底图，文件名不变，底图可照常
  继续发布/合并；首次写入新 manifest 后升级为 `version: 2`（分层结构）。

## 数据目录布局

```
data/
  manifest.json            # 权威段清单（v2：按层分组，有序 = 优先级），原子替换
  overlay-state.json       # 临时图层开关（原子替换，含 updated_at）
  segments/
    seg-000001.jsonl       # 底图段（旧卷保持原文件名）
    ovl-000001.jsonl       # 临时图层段
    ...
```

段文件首行：
`{"type":"header","segment_id":1,"kind":"batch|merged","created_at":...,"merged_from":[...],"layer":"base|overlay"}`，
之后每行：`{"z":..,"x":..,"y":..,"op":"put","summary":{...},"ts":...}`、
`{"z":..,"x":..,"y":..,"op":"del","ts":...}`（底图=撤下，临时层=留白），或临时层的
`{"z":..,"x":..,"y":..,"op":"revoke","ts":...}`。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查（含 `overlay_enabled`） |
| POST | `/tiles/publish` | 发布一批底图瓦片 → 追加一个底图段（201） |
| POST | `/tiles/unpublish` | 撤下一批底图瓦片 → 追加一个底图段（201） |
| GET | `/tiles/{z}/{x}/{y}` | 查摘要；未发布/已撤下/留白返回 404 |
| GET | `/overlay` | 临时图层开关状态 + `has_overrides` |
| PUT | `/overlay` | 启用/停用（`{"enabled": true|false}`），先持久化后生效 |
| POST | `/overlay/tiles/publish` | 临时图层发布摘要（201） |
| POST | `/overlay/tiles/blank` | 临时图层留白（201） |
| POST | `/overlay/tiles/revoke` | 撤销临时覆盖（201） |
| GET | `/segments?layer=base\|overlay` | 某层在用段列表（按优先级排序） |
| POST | `/merges` | 合并某层相邻段；`layer` 默认 `base`，`pause_before_swap` 控制是否暂停 |
| GET | `/merges` / `/merges/{id}` | 合并状态查询 |
| POST | `/merges/{id}/commit` | 提交暂停中的合并（换段 + 回收） |

坐标合法性：`0 <= z <= 30` 且 `0 <= x,y < 2^z`，否则 422。`layer` 非法 → 422；
合并请求引用的段号不在该层 → 404。

## 启动

### Docker Compose（推荐）

```bash
docker compose up --build -d
curl localhost:8000/health
```

数据持久化在命名卷 `tile-data`（容器内 `/data`），重启容器沿用同一卷，包括临时
图层开关。单 worker 单写者设计，不要水平扩容副本共用一个卷。

### 本地开发

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
TILE_INDEX_DATA_DIR=./data .venv/bin/uvicorn app.main:app --port 8000
```

## 调用示例

### 底图：发布 / 查询 / 撤下

```bash
# 发布一批（追加底图段 1）
curl -X POST localhost:8000/tiles/publish -H 'content-type: application/json' -d '{
  "tiles": [
    {"z":3,"x":1,"y":1,"summary":{"file":"3-1-1.pbf","bytes":14230,"sha256":"aaa"}},
    {"z":3,"x":2,"y":2,"summary":{"file":"3-2-2.pbf","bytes":9812,"sha256":"bbb"}}
  ]}'

# 再发一批更新 3/1/1（追加段 2），查询以最后一次操作为准
curl -X POST localhost:8000/tiles/publish -H 'content-type: application/json' -d '{
  "tiles": [{"z":3,"x":1,"y":1,"summary":{"file":"3-1-1.pbf","bytes":15001,"sha256":"ccc"}}]}'
curl localhost:8000/tiles/3/1/1        # -> sha256=ccc, segment_id=2, layer=base

# 撤下 3/2/2（追加段 3）
curl -X POST localhost:8000/tiles/unpublish -H 'content-type: application/json' -d '{
  "tiles": [{"z":3,"x":2,"y":2}], "reason":"stale source"}'
curl -w '\nHTTP %{http_code}\n' localhost:8000/tiles/3/2/2
# {"detail":"tile is unpublished"}  HTTP 404
```

### 临时图层：临时摘要 / 留白 / 撤销 / 开关

```bash
curl localhost:8000/overlay                       # {"enabled":false,"has_overrides":false}

# 临时摘要 3/1/1、留白 3/2/2（各追加一个 ovl 段）
curl -X POST localhost:8000/overlay/tiles/publish -H 'content-type: application/json' -d '{
  "tiles":[{"z":3,"x":1,"y":1,"summary":{"file":"3-1-1.detour.pbf","sha256":"tmp"}}],
  "source":"road-reroute"}'
curl -X POST localhost:8000/overlay/tiles/blank -H 'content-type: application/json' -d '{
  "tiles":[{"z":3,"x":2,"y":2}], "reason":"road closed"}'

# 停用状态下查询仍走底图
curl localhost:8000/tiles/3/1/1                   # layer=base, sha256=ccc

# 启用（先持久化再生效）
curl -X PUT localhost:8000/overlay -H 'content-type: application/json' -d '{"enabled":true}'
curl localhost:8000/tiles/3/1/1                   # layer=overlay, sha256=tmp
curl -w '\nHTTP %{http_code}\n' localhost:8000/tiles/3/2/2
# {"detail":"tile is blanked in overlay"}  HTTP 404

# 撤销 3/1/1 的覆盖 -> 读取最新底图
curl -X POST localhost:8000/overlay/tiles/revoke -H 'content-type: application/json' -d '{
  "tiles":[{"z":3,"x":1,"y":1}]}'
curl localhost:8000/tiles/3/1/1                   # layer=base

# 停用 -> 全部按底图查询
curl -X PUT localhost:8000/overlay -H 'content-type: application/json' -d '{"enabled":false}'
```

### 底图 / 临时图层各自合并

```bash
# 底图合并段 1..2，暂停在换段前
curl -X POST localhost:8000/merges -H 'content-type: application/json' -d '{
  "first_segment_id":1, "last_segment_id":2, "pause_before_swap":true}'

# 临时图层合并（独立段号空间）
curl -X POST localhost:8000/merges -H 'content-type: application/json' -d '{
  "layer":"overlay", "first_segment_id":1, "last_segment_id":2}'
curl 'localhost:8000/segments?layer=overlay'
```

一键演示（服务运行时执行）：

- `./scripts/demo.sh http://localhost:8000` —— 底图发布/撤下 + 暂停合并
- `./scripts/overlay-demo.sh http://localhost:8000` —— 临时图层：留白在合并后仍
  盖住随后补发的底图，停用后查到该格底图摘要

## 测试

```bash
.venv/bin/pip install pytest httpx
.venv/bin/python -m pytest tests/ -q
```

覆盖：最后一笔生效、撤下 404、坐标校验、合并只留最后一笔、tombstone 保留/丢弃
两条规则、暂停期间发布优先级、合并写盘/manifest 失败回退、换段冲突 409、
文件回收、重启恢复；临时图层默认停用、临时摘要/留白/撤销、启停不改写段、开关
持久化、开关保存失败继续按原状态供图、非法/损坏开关文件回退停用、分层合并与
留白保留、旧 v1 卷迁移、临时层合并重启恢复。

## 待办（已知限制）

- 合并状态（`PREPARED` 等）只在内存中；进程重启后暂停中的合并丢失，其合并文件
  作为孤儿被启动清理删除（安全但需重做合并）。可加 merge journal 持久化。
- 临时图层开关状态不参与版本化/审计；若需要"谁在何时启用"需另接审计日志。
- 查询为按段倒序扫描，段数很多时可加内存解析缓存或定期全量压实。
- 回收被替换文件是 best-effort；删除失败仅记日志，依赖重启清理兜底。
- 单写者：多副本部署需要外部锁或主从方案。
- 撤下接口目前对从未发布过的坐标也会记录 tombstone（无害，合并时会按规则清掉）。
