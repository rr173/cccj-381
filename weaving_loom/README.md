# 织造工坊实训机：按拍排梭、断点继续、裁样后端与协作改稿/试织发布

本地 HTTP 后端，不接硬件。织机侧实现按拍排梭求解、三级排序择优、无解阻塞定位、
逐拍回执事实纪律、暂停累计核对、换梭与恢复规划，并附带小织机穷举对照验证。
裁样侧（`loom/cutting.py`）实现布卷登记（绑定已完成会话与矩形格图）、订单样片
补排（最大份数 + 字典序落点）、裁切单领取与结果报告（幂等/矛盾拒绝）、矩形疵区
处理（占用撤销/裁出隔离）、领单与报疵的并发先后，以及原子落盘的重启恢复。
协作改稿侧（`loom/drafts.py`）实现图样多版本、离线编辑批次的身份化三方合并与
整批冲突拒绝、指定版本+夹具的模拟试织留档、成功试织冻结发布，以及实训机凭发布
编号开机（参数冻结），全部记录原子落盘、重启可续。

## 领域规则

- 每把梭子有：颜色、当前位置、整数余线、整梭容量（夹具给定）。
- 每拍每把梭恰好一个动作：
  - `wait` 空等；
  - `replace` 换上一整梭新线（按夹具容量装满，覆盖旧余线；排序只数操作次数，与装入单位数无关）；
  - `move` 沿一扇**门**移动到邻区并织入一个单元，耗 1 单位线。
- 门规定：哪把梭、从哪到哪、哪些拍可用。
- 夹具冲突对：两条移动即使物理上能串成同拍，也**不可同拍并行**。
- 同拍结束时非空梭（余线 > 0）：
  - 静止占位的非空梭不能被进入、不能与其它非空梭并列同位；
  - 同区多梭仅当本拍**全部由移动进入且同色**时允许汇聚（共同织入同一颜色）；
  - 非空梭之间不能互换位置。
- 已有布面不可重复织入；移动必须满足门可用拍、出发位置、颜色匹配、余线 > 0。
- 图样一行的全部单元必须在同一个有移动的拍内织完；整拍空等不推进图样行。

### 排序（逐级择优，字典序最小）

1. 换线操作总次数最少；
2. 总拍数最少；
3. 逐拍、按梭 ID 排序后的动作序列字典序最小：
   动作顺序 `空等(0) < 换线(1) < 移动(2)`，移动再按目标编号升序。

无解时返回一处约束阻塞位置（图样行、区域、所需颜色、拍窗口、逐梭可达报告与原因）。

## 断点继续的事实纪律

- 计划下达（dispatch）不算已织；事实只来自已受理的实际回执。
- 暂停回执带至末拍的**完整累计实况**（每个已执行拍的所有梭动作）：
  - 已受理拍须与历史计划逐拍吻合，否则拒绝暂停；
  - 累计记录必须完整覆盖 `1..last_executed_beat`，缺拍只能由记录补齐，**不允许从计划猜测**。
- 换梭前必须暂停；按**这一刻的实际位置**取走梭子，替代只改变夹具/实况并使旧计划在确认前缀之外作废。
- 恢复规划：不能再发已执行过的拍号；可重用前计划**尚未发出**且动作完全相同的拍。
- 针对已取消/已取代计划、超出其确认前缀的迟到回执一律拒绝并登记。

## 裁样业务规则

### 布卷登记（`POST /rolls`）

- `session_id` 必须是本服务中**已完成**（`status=completed`）的织机会话；
  同一汇话只能登记一卷（重复返回 409）。
- `grid` 是矩形格图（行列均从 0 开始）：每格填该格对应的**已织区域编号**
  （即会话 `progress.woven[].zone`）或 `null`（无布）。
- 会话的每个已织区域在格图中必须**恰好出现一次**：多缺、重复、引用未知区域、
  行宽不齐均返回 400。
- 格内颜色不取请求体，一律以会话确认布面 `woven[zone]` 为准，并在登记时
  快照进布卷；此后布卷独立于织机会话保存（会话仅用于登记校验）。

### 订单与补排（`POST /orders`、`POST /orders/{id}/arrange`）

- 订单 `items` 按顺序列出每份样片：`pattern` 为矩形颜色图（内芯），
  `margin` 为四周**同宽**留边格数（非负整数）；方向固定，不旋转。
- 合法落点条件：
  - 内芯逐格与布卷该坐标的区域颜色一致；
  - 内芯 + 留边的整块裁切矩形（高 `len(pattern)+2*margin`）全部落在同一卷的
    非 `null` 已织格内（留边格只要求有布，不比对颜色）；
  - 不触及疵点矩形、已裁永久耗用范围、任何订单的有效占用
    （未领单占用与已领单未结案工单都算占用，跨订单、跨布卷全局互斥）。
- 补排时**保留**仍有效的占用与已满足样片，只对其余（缺份/释放/撤销/隔离后
  恢复）样片求解：一次找出能**同时排下的最多份数**（精确回溯 + 记忆化）。
- 数量并列时按订单样片顺序逐件比较落点，落点键为
  `(布卷 ID, 裁切范围左上角行, 列)` 升序；缺份视为无穷大，排在任何落点之后。
  求解器先求最大份数 `K`，再按顺序贪心构造字典序最小的 `K` 份方案。
- 补排响应与 `GET /orders/{id}` 对每份返回 `state`
  （`satisfied` / `claimed` / `reserved` / `missing`）、整块 `range`、
  内芯 `inner`、`occupancy_id`、`ticket_id`、`cut_id` 或缺份原因。

### 裁切单与报告（`POST /tickets`、`POST /tickets/{id}/report`）

- 裁床凭补排返回的 `occupancy_id` 领单；可带客户端 `ticket_id`（唯一编号），
  不带则服务端生成 `CUT-XXXXXXXXXXXX`。领单把占用从 `reserved` 翻为
  `claimed` 并绑定工单；同一占用并发/重复领单只有一张单生效：
  相同编号重放返回原单（200 + `replayed`），不同编号领同一占用返回 409。
- 报告 `{"result":"cut"}`：裁切范围**永久耗用**，生成裁出记录；
  报告 `{"result":"uncut"}`：占用释放，样片回到缺份，可再次补排。
- 同一工单相同结果重送返回**原受理结果**（`duplicate=true`）；
  已结案工单改报矛盾结果返回 409。工单与报告回执均落盘。
- `GET /orders/{id}` 的 `tickets` / `open_tickets` 可找回未结案裁切单；
  `GET /tickets/{id}` 查单。

### 报疵（`POST /rolls/{id}/defects`）

疵区为格图坐标内的矩形 `{row0,col0,row1,col1,reason?}`（自动归一化、
越界 400）。报疵与领单在同一把业务锁上串行，结局按受理先后明确分流：

- 疵区触及**尚未领单**的占用：立即撤销该占用（`revoked_occupancies`），
  原范围内其余合格格随占用释放，仅疵点格继续封锁，样片可补排；
  此后再领该旧占用返回 409（报疵先受理）。
- 疵区触及**已领单（open）**范围：工单标记待隔离（`flagged_tickets`），
  原单继续独占原范围等裁床结案（领单先受理）；报告 `cut` 时该次裁出记录
  置为隔离，订单恢复缺份可补排，原范围仍永久耗用。
- 疵区触及**已裁**范围：对应裁出记录立即隔离（`quarantined_cuts`），
  已满足样片退回缺份；原范围永久耗用。
- `GET /quarantine` 与订单详情的 `quarantined_cuts` 可查询全部隔离裁出记录。

### 并发与持久化

- HTTP 服务为 `ThreadingHTTPServer`，所有路由在每服务实例的 `ServerState.lock`
  内分派；裁样服务另有 `RLock` 串行化状态迁移与落盘。并发争抢同一占用时
  不会发出两张裁切单（测试含 24 线程同领一单与 120 轮领单/报疵竞态）。
- 裁样状态每次变更后原子写入 `<data-dir>/cutting_state.json`
  （临时文件 + `os.replace` + fsync）。启动时自动加载：重启后布卷、订单、
  占用、工单、裁出记录、疵区与幂等回执均可查询并继续办理
  （测试覆盖重启前后回报同一张工单）。
- `--data-dir` 或环境变量 `WEAVING_CUT_DATA` 指定目录；默认
  `<仓库根>/data`。`make_server(..., data_dir=None)` 为纯内存（测试用）。
  织机会话本身仍为内存态（沿用既有设计），但布卷登记时已快照颜色与格图，
  裁样业务不依赖会话后续存活。

## 协作改稿与试织发布规则（`loom/drafts.py`）

### 图样初稿与版本

- 图样（`/patterns`）只保存图样本体：沿用既有**行 + `[区域, 颜色]`**格式
  （与 `/sessions`、`/solve` 的 `pattern` 完全同一套 `parse_pattern` 校验：
  非空数组、每行是单元数组、同一行内区域不得重复）。
- `POST /patterns` 用 `{id?, pattern}` 建初稿，得到 **v1**；之后每次被受理的
  交回批次都追加一个新版本（版本号单调递增），即使合并结果与当前内容一模一样
  （收敛合并或原样改回）也产生新版本——版本代表一次交稿事件。
- 每一行都有跨版本稳定的**行身份 `row_id`**（与行号无关）：移动不改身份，
  删行才消失；查询版本时响应里的 `row_ids` 与 `pattern` 行平行。
- `GET /patterns/{id}` 取当前版本与全部版本/试织/发布摘要；
  `GET /patterns/{id}/versions/{v}` 取指定版本（含原始批次、逐操作解析与落账事件）。

### 交回批次与合并语义

`POST /patterns/{id}/revisions`，请求体 `{"base_version": <编辑时看到的版本>,
"operations": [ ... ]}`。`base_version` 必须是该图样曾存在的版本（旧稿可直接
交回，无需先取最新稿）。四种操作的行号全部是**基准版本坐标、从零开始**：

| 操作 | JSON | 定位含义 |
| --- | --- | --- |
| 改色 | `{"op":"recolor","row":i,"zone":z,"color":"C"}` | 基准第 `i` 行中已有区域 `z` 改色 |
| 删除整行 | `{"op":"delete","row":i}` | 删除基准第 `i` 行 |
| 插入一行 | `{"op":"insert","position":p,"row":[[z,c],...]}` | 插到基准第 `p` 行**紧前方**；`p=基准行数` 表示追加末尾 |
| 移动一行 | `{"op":"move","row":i,"before":p}` | 把基准第 `i` 行移到基准第 `p` 行紧前方；`p=基准行数` 表示移到末尾 |

- 批次**按给出的顺序应用**，但所有行号/定位先解析成基准版本的行身份：
  定位不随本批前面操作造成的行号增减而偏移。例：基准 `[R0,R1,R2]`，批次先
  `move row 0 before 2`（当前变 `[R1,R0,R2]`）再 `insert position 1`，
  插入锚点仍是基准行 1（R1），而不是移位后的下标 1（R0）。
- 本批新插入的行没有基准身份，批内任何操作都不能引用它（用超过基准行数的
  行号引用只会得到基准越界 400；新行要等下次取稿拿到新版本后才能引用）。
- 同一选项定位行连续插入时，按批内顺序「先来者在前」（每次都插到锚点紧前方）。

**与基准之后已提交交稿的合并（身份化三方合并）：**

- 改色跟着原来的行走：目标行即使被别人显式移动过，改色仍作用在同一 `row_id`
  上它当前的位置。
- 插入/移动跟随仍存在的定位行：锚点身份还在当前版本，就按它的当前位置放置；
  锚点已被删除则冲突。
- 行身份删除优先于内容：某行删掉后，即使别人插回内容完全相同的一行（新
  `row_id`），写给旧行身份的改色/删除/移动仍一律 `target_row_deleted` 冲突。
- 同一色格（`row_id + zone`）在基准之后被改过色：仅当本批要写的颜色与
  **当前颜色相同**时才可合并（响应 `converged_op_indexes` 标注收敛）；
  否则 `concurrent_recolor` 冲突，并回传基准色/当前色/本批色与历史改色事件。
- 要删除的行在基准之后**被改过色**（`delete_row_recolored`）或**被显式移动
  过**（`delete_row_moved`）→ 冲突；要移动的源行在基准之后已被显式移动过
  （`move_row_already_moved`）→ 冲突。
- 冲突一次性收集本批**全部**问题，HTTP `409`，响应 `conflicts[]` 每条含
  `code`、`op_index`、原始 `op`、`base_location`（原稿位置）、`row_id` 与
  `detail`；**整批不生效**（先在副本上计算，全部通过才追加版本）。
- 提交前对应用整批后的图样再跑一次既有 `parse_pattern` 格式闸门；任何非法
  形状（含插入行内区域重复）返回 400/409 且不落版本。

### 模拟试织与发布

- `POST /patterns/{id}/trials`：`{"version"?（默认当前）, "fixture": {...},
  "horizon"?（拍数上限，正整数；省略走求解器默认）, "trial_id"?}`。
  直接调用现有 `loom.solver.solve`（与 `/solve`、开会话同一求解与排序），
  返回 `201` 且记录 `status: "success" | "blocked"` 与完整 `result`
  （成功含计划/换线数/末拍；阻塞含 `blocker`）。试织记录与夹具原样快照落盘，
  可用 `GET /trials/{tid}`、`GET /patterns/{id}/trials` 查询。
- `POST /patterns/{id}/publications`：`{"trial_id", "publish_id"?}`。发布闸门：
  1. 试织必须存在且属于该图样；2. `status=success`（阻塞试织 409）；
  3. **试织所属版本必须仍是当前版本**——稿子一旦交回产生新版本，旧试织立即
     过期（即使新版本内容与旧版一模一样，也必须对新版本重新试织）；
  4. 一条成功试织只能发布一次；发布编号不可重复。
- 发布记录 `PUB-*` **冻结**试织时的 `pattern`（该版本图样）、`fixture`
  （夹具 JSON 快照）与 `horizon`（拍数上限）；此后草稿改版、再发布都不改变
  已有发布。`GET /publications`、`GET /publications/{id}`、
  `GET /patterns/{id}/publications` 可查。

### 凭发布编号开机

- 既有 `POST /sessions` 新增互斥的发布模式：
  `{"id"?: 会话ID, "publish_id": "PUB-..."}` → 服务端取出发布快照，用冻结的
  夹具/图样/拍数上限构造 `Session`（立即求解并下达初始计划；无解会按既有
  规则返回 422 + blocker，正常发布只可能来自成功试织）。响应额外带
  `publish_id`、`pattern_draft_id`、`pattern_version`。
- 发布开机后的会话与发布快照、草稿后续版本完全独立；旧发布在草稿多次改版、
  服务重启后仍可正常开机并跑完。
- 原有 `{"id"?, "fixture": {...}, "pattern": [...], "horizon"?}` 直接提交
  图样开会话的用法原样保留；两种模式同时提供 `publish_id` 与 `fixture/pattern`
  返回 400；未知发布编号 404。

### 并发与持久化

- 所有 HTTP 路由仍在每服务实例 `ServerState.lock`（RLock）内分派；
  `DraftService` 另有同一把业务锁串行化「冲突检查 + 副本合并 + 追加版本 +
  落盘」，并发交稿一律按**同一份最新草稿**判定（测试含 12 线程同基准不同
  颜色交稿：恰好 1 批 201、11 批 409；12 线程同试织并发发布：恰好 1 张）。
- 改稿状态每次变更后原子写入 `<data-dir>/draft_state.json`
  （临时文件 + `os.replace` + fsync），与裁样状态文件并列。启动自动加载：
  重启后图样版本、行身份、批次审计、试织记录、发布快照均可查询，可继续向
  已有图样交回旧稿，也可凭旧发布编号开机（`examples/collab_demo.py` 含
  真实子进程重启演练）。`data_dir=None` 时为纯内存（测试用）。

## 运行

依赖：仅 Python 3.11 标准库。

```bash
# 启动本地 HTTP 服务（裁样数据默认持久化到 ./data）
PYTHONPATH=. python3 -m loom.server --host 127.0.0.1 --port 8080

# 端到端织机演示（下达/回执/暂停/换梭/恢复/迟到回执拒绝）
PYTHONPATH=. python3 demo.py

# 裁样可复跑 HTTP 示例：真实子进程起服务 -> 织完会话 -> 登记/建单/补排
# -> 领单 -> 重启进程 -> 报疵/报告/隔离/补裁/幂等重送（约 1 秒，每次全新临时目录）
python3 examples/cutting_demo.py

# 协作改稿/试织发布可复跑 HTTP 示例：真实子进程起服务 -> 初稿/试织/发布
# -> 旧发布开机织完 -> 两批旧稿身份化合并 -> 冲突整批拒绝 -> 收敛合并
# -> 过期试织发布被拒 -> 重启 -> 查记录/交旧稿/旧发布再开机（约 5 秒）
python3 examples/collab_demo.py

# 全部测试（织机 32 + 裁样 30 + 协作改稿/试织发布 40，
# 含 HTTP 争抢、冲突合并、重启恢复、并发交稿/发布与两个子进程示例）
PYTHONPATH=. python3 -m unittest tests.test_loom tests.test_cutting tests.test_collab -v
# 只跑协作改稿模块
PYTHONPATH=. python3 -m unittest tests.test_collab -v
```

> 说明：本仓库代码可在 `python3 -I` 隔离模式下导入运行（仅用标准库）；
> 但 `-I` 会忽略 `PYTHONPATH`，命令行启动模块时请用上面的普通方式，
> 或在脚本内 `sys.path.insert(...)` 后再用 `-I`。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/sessions` | 创建会话并下达初始计划（无解返回 422 + blocker）；除 `fixture+pattern` 直接提交外，支持 `{"publish_id": "PUB-..."}` 凭发布编号用冻结参数开机 |
| POST | `/sessions/{id}/dispatch` | 下一拍计划下达（不算已织） |
| POST | `/sessions/{id}/receipts` | 逐拍实际回执 |
| POST | `/sessions/{id}/pause` | 暂停，可带完整累计记录 |
| POST | `/sessions/{id}/swap` | 暂停态按实际位置换梭 |
| POST | `/sessions/{id}/replan` | 恢复规划（标注重用拍） |
| POST | `/sessions/{id}/resume` | 恢复运行 |
| POST | `/sessions/{id}/cancel` | 取消当前计划 |
| GET | `/sessions/{id}/progress` | 实作进度 |
| GET | `/sessions/{id}/recovery` | 恢复方案查询 |
| POST | `/solve` | 一次性排梭求解 |
| POST | `/crosscheck` | 小织机穷举对照（可传夹具/图样，或随机批量） |
| POST | `/patterns` | 创建图样初稿 `{id?, pattern}`（既有行/[区域,颜色]格式） |
| GET | `/patterns` | 图样列表（当前版本/行数/试织/发布计数） |
| GET | `/patterns/{id}` | 图样详情：当前版本（含 row_ids）+ 版本/试织/发布摘要 |
| GET | `/patterns/{id}/versions/{v}` | 查询指定版本草稿（含原始批次与合并解析） |
| POST | `/patterns/{id}/revisions` | 交回一批修改 `{base_version, operations[]}`；成功 201 出新版本，冲突 409 + `conflicts[]` 整批不生效 |
| POST | `/patterns/{id}/trials` | 模拟试织 `{version?, fixture, horizon?, trial_id?}`；201 记录 success/blocked + 求解结果 |
| GET | `/patterns/{id}/trials` | 该图样全部试织记录 |
| GET | `/trials/{tid}` | 试织记录详情（含夹具快照与结果） |
| POST | `/patterns/{id}/publications` | 发布 `{trial_id, publish_id?}`：仅当前版本的成功试织可发布，冻结图样/夹具/上限 |
| GET | `/patterns/{id}/publications` | 该图样全部发布记录 |
| GET | `/publications` | 全部发布记录 |
| GET | `/publications/{pid}` | 发布详情（冻结的 pattern/fixture/horizon） |
| POST | `/rolls` | 登记布卷：`{id?, session_id, grid}`，格图填区域号/`null` |
| GET | `/rolls` / `/rolls/{id}` | 布卷列表 / 详情（格图、颜色快照、疵区） |
| POST | `/rolls/{id}/defects` | 报矩形疵区 `{row0,col0,row1,col1,reason?}` |
| POST | `/orders` | 建订单：`{id?, items:[{name?, pattern, margin}]}` |
| GET | `/orders` / `/orders/{id}` | 订单列表 / 详情（每份状态、工单、隔离记录） |
| POST | `/orders/{id}/arrange` | 补排：最大份数 + 字典序落点，返回每份范围/状态/缺份 |
| POST | `/tickets` | 领单：`{occupancy_id, ticket_id?}`（同编号重放幂等） |
| GET | `/tickets/{id}` | 裁切单查询 |
| POST | `/tickets/{id}/report` | 报告 `{result:"cut"|"uncut"}`（同结果重送幂等、矛盾 409） |
| GET | `/quarantine` | 已隔离裁出记录查询 |
| GET | `/health` | 健康检查（含裁样计数与持久化目录） |

### 裁样调用示例（curl）

```bash
# 1) 先按既有织机接口把会话跑到 completed，progress.woven 给出区域与颜色
# 2) 登记布卷：3x4 格图，区域 1..12 各出现一次（颜色以会话为准）
curl -s -X POST localhost:8080/rolls -H 'Content-Type: application/json' -d '{
  "id": "ROLL-1", "session_id": "sess-1",
  "grid": [[1,2,3,4],[5,6,7,8],[9,10,11,12]] }'

# 3) 建订单（内芯 1x1 颜色 R，四周留边 1 格 -> 整块 3x3）
curl -s -X POST localhost:8080/orders -H 'Content-Type: application/json' -d '{
  "id": "ORD-1",
  "items": [{"name": "样片甲", "pattern": [["R"]], "margin": 1}] }'

# 4) 补排 -> items[0].range / occupancy_id
curl -s -X POST localhost:8080/orders/ORD-1/arrange

# 5) 领单（可自带唯一编号）
curl -s -X POST localhost:8080/tickets -H 'Content-Type: application/json' \
  -d '{"occupancy_id": "OCC-...", "ticket_id": "CUT-0001"}'

# 6) 报告结果（重送同一请求返回 duplicate 原回执；改报另一结果 409）
curl -s -X POST localhost:8080/tickets/CUT-0001/report \
  -H 'Content-Type: application/json' -d '{"result": "cut"}'

# 7) 报疵与查询
curl -s -X POST localhost:8080/rolls/ROLL-1/defects \
  -H 'Content-Type: application/json' \
  -d '{"row0":1,"col0":1,"row1":2,"col1":2,"reason":"油污"}'
curl -s localhost:8080/orders/ORD-1
curl -s localhost:8080/quarantine
```

### 协作改稿与发布调用示例（curl）

```bash
# 0) 启动服务（改稿/试织/发布状态持久化到 ./data/draft_state.json）
PYTHONPATH=. python3 -m loom.server --host 127.0.0.1 --port 8080

# 1) 用既有行/[区域,颜色]格式建初稿 v1（单梭 R 链，区域 1..3）
curl -s -X POST localhost:8080/patterns -H 'Content-Type: application/json' -d '{
  "id": "PAT-1",
  "pattern": [[[1,"R"]], [[2,"R"]], [[3,"R"]]] }'

# 2) 编辑员对指定版本 + 夹具 + 拍数上限做模拟试织（成功/阻塞都留档）
curl -s -X POST localhost:8080/patterns/PAT-1/trials \
  -H 'Content-Type: application/json' -d '{
  "trial_id": "TR-1", "version": 1, "horizon": 10,
  "fixture": {"shuttles":[{"id":"S1","color":"R","position":0,"thread":8,"capacity":8}],
    "gates":[{"id":"G1","shuttle":"S1","src":0,"dst":1,"beats":[1,2,3,4,5,6,7,8,9,10]},
             {"id":"G2","shuttle":"S1","src":1,"dst":2,"beats":[1,2,3,4,5,6,7,8,9,10]},
             {"id":"G3","shuttle":"S1","src":2,"dst":3,"beats":[1,2,3,4,5,6,7,8,9,10]}],
    "conflicts":[]}}'

# 3) 只有仍为当前版本的成功试织能发布；发布编号冻结图样/夹具/上限
curl -s -X POST localhost:8080/patterns/PAT-1/publications \
  -H 'Content-Type: application/json' \
  -d '{"trial_id":"TR-1","publish_id":"PUB-OLD"}'

# 4) 离线编辑交回基于 v1 的一批修改（行号/定位均按 v1 从零开始）：
#    把第 0 行移到第 2 行之前；在基准第 1 行前插入新行；给基准第 2 行区域 3 改色
curl -s -X POST localhost:8080/patterns/PAT-1/revisions \
  -H 'Content-Type: application/json' -d '{
  "base_version": 1,
  "operations": [
    {"op":"move","row":0,"before":2},
    {"op":"insert","position":1,"row":[[4,"R"]]},
    {"op":"recolor","row":2,"zone":3,"color":"R"} ]}'

# 5) 旧稿批次与最新稿冲突时返回 409，conflicts 逐条指出操作序号与原稿位置，
#    整批不生效（例如：删除的行在 v2 已被显式移动 -> delete_row_moved）
curl -s -i -X POST localhost:8080/patterns/PAT-1/revisions \
  -H 'Content-Type: application/json' -d '{
  "base_version": 1,
  "operations": [{"op":"delete","row":0}]}'

# 6) 查询当前 / 指定版本
curl -s localhost:8080/patterns/PAT-1
curl -s localhost:8080/patterns/PAT-1/versions/1

# 7) 实训机凭发布编号开机（使用试织时冻结的参数，不受后续改稿影响），
#    之后照常 dispatch / receipts 跑到 completed
curl -s -X POST localhost:8080/sessions -H 'Content-Type: application/json' \
  -d '{"id":"train-sess-1","publish_id":"PUB-OLD"}'

# 8) 查询试织与发布记录
curl -s localhost:8080/patterns/PAT-1/trials
curl -s localhost:8080/publications/PUB-OLD
```

> 完整可复跑的端到端剧情（含两名离线编辑的身份化合并、五条冲突、收敛合并、
> 过期试织、子进程重启后交旧稿与旧发布开机）见
> `python3 examples/collab_demo.py`；其断言由
> `tests/test_collab.py::TestCollabDemoScript` 自动执行。

## 模块

- `loom/model.py`：领域模型、夹具/图样解析、逐拍合法性兑现。
- `loom/solver.py`：记忆化按拍 DFS、三级排序、无解阻塞诊断。
- `loom/session.py`：计划版本、回执状态机、暂停核对、换梭、恢复。
- `loom/brute.py`：独立穷举器与随机夹具生成，交叉验证求解器最优性。
- `loom/cutting.py`：裁样领域——格图登记校验、最大份数/字典序补排求解、
  占用/裁切单/报告状态机、疵区三分支、领单-报疵并发串行化、JSON 原子持久化。
- `loom/drafts.py`：协作改稿与试织发布领域——图样多版本与稳定行身份、
  批次解析与基准坐标、身份化三方合并与冲突收集（整批原子）、试织求解留档、
  发布闸门与参数冻结、`draft_state.json` 原子持久化与重启恢复。
- `loom/server.py`：线程化本地 HTTP 适配器（织机 + 裁样 + 改稿/试织/发布路由、
  `/sessions` 支持 `publish_id` 开机、`--data-dir`）。
- `examples/cutting_demo.py`：可复跑的裁样 HTTP 端到端示例（含子进程重启）。
- `examples/collab_demo.py`：可复跑的协作改稿/试织发布 HTTP 端到端示例
  （成功合并、冲突整批拒绝、收敛、过期闸门、重启续交与旧发布开机）。
- `tests/test_cutting.py`：裁样 30 个测试（争抢、报疵补裁、重启回报同单等）。
- `tests/test_collab.py`：协作改稿/试织发布 40 个测试（合并身份语义、全部冲突
  规则、试织/发布闸门、发布开机跑通、并发交稿/发布、重启持久化、子进程示例）。
